"""OPT-04 业务口径词典（dataset_glossary）与 -- UNANSWERABLE: 协议测试。"""

import io
import sqlite3

import pandas as pd
import pytest

from api.datasets import (
    MAX_GLOSSARY_TERMS,
    get_glossary_text_for_table,
    list_glossary,
    register_upload,
    replace_glossary,
)
from api.errors import APIError, ErrorCode
from api.services import DataQueryService
from src.query_engine import QueryEngine
from tests.test_query_engine import FakeLLM


def test_glossary_crud_and_limits(tmp_path):
    db = str(tmp_path / "glossary.db")
    # 默认 orders 表可直接读写词典
    assert list_glossary(db, "orders") == []

    saved = replace_glossary(
        db,
        "orders",
        [
            {
                "term": "有效订单",
                "definition": "已完成且金额大于 0 的订单",
                "sql_expr": "order_status = '已完成' AND amount > 0",
            }
        ],
    )
    assert len(saved) == 1
    assert saved[0]["dataset_id"] == "orders"
    assert saved[0]["term"] == "有效订单"

    prompt_text = get_glossary_text_for_table(db, "orders")
    assert "有效订单" in prompt_text
    assert "order_status = '已完成'" in prompt_text

    # 空库不建文件
    missing = tmp_path / "missing.db"
    assert get_glossary_text_for_table(str(missing), "orders") == ""
    assert not missing.exists()

    # 未知数据集 -> 404 TABLE_NOT_FOUND
    with pytest.raises(APIError) as exc_nf:
        list_glossary(db, "nonexistent_ds")
    assert exc_nf.value.code is ErrorCode.TABLE_NOT_FOUND
    assert exc_nf.value.status == 404

    # 重复术语 -> 422
    with pytest.raises(APIError) as exc_dup:
        replace_glossary(
            db,
            "orders",
            [
                {"term": "GMV", "definition": "总额"},
                {"term": "gmv ", "definition": "重复"},
            ],
        )
    assert exc_dup.value.status == 422

    # 超出长度 -> 422
    with pytest.raises(APIError) as exc_len:
        replace_glossary(db, "orders", [{"term": "x" * 61, "definition": "d"}])
    assert exc_len.value.status == 422

    # 超出 30 条上限 -> 422
    too_many = [{"term": f"T{i}", "definition": "定义"} for i in range(MAX_GLOSSARY_TERMS + 1)]
    with pytest.raises(APIError) as exc_max:
        replace_glossary(db, "orders", too_many)
    assert exc_max.value.status == 422


def test_glossary_http_routes_and_uploaded_dataset_scope(api_test_client, monkeypatch):
    client = api_test_client()
    with client:
        # 上传一个真实数据集
        csv_buf = io.StringIO()
        pd.DataFrame({"dept": ["研发", "市场"], "cost": [100.0, 200.0]}).to_csv(csv_buf, index=False)
        info = register_upload(client.db, "dept.csv", csv_buf.getvalue().encode("utf-8"))
        ds_id = info["id"]

        put_resp = client.put(
            f"/api/v1/datasets/{ds_id}/glossary",
            json={
                "items": [
                    {
                        "term": "部门人均成本",
                        "definition": "成本总额",
                        "sql_expr": "SUM(cost)",
                    }
                ]
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        body = put_resp.json()
        assert body["code"] == "OK"
        assert len(body["data"]) == 1
        assert body["data"][0]["term"] == "部门人均成本"

        get_resp = client.get(f"/api/v1/datasets/{ds_id}/glossary")
        assert get_resp.status_code == 200
        assert len(get_resp.json()["data"]) == 1

        # 未知 dataset -> 404
        not_found = client.get("/api/v1/datasets/nope/glossary")
        assert not_found.status_code == 404
        assert not_found.json()["code"] == "TABLE_NOT_FOUND"

        # 超长/非法输入 -> 422
        too_long = client.put(
            "/api/v1/datasets/orders/glossary",
            json={"items": [{"term": "a" * 65, "definition": "d"}]},
        )
        assert too_long.status_code == 422

    # 未鉴权 -> 401
    unauth = api_test_client(with_header=False)
    with unauth:
        assert unauth.get("/api/v1/datasets/orders/glossary").status_code == 401
        assert unauth.put("/api/v1/datasets/orders/glossary", json={"items": []}).status_code == 401


def test_query_engine_forwards_glossary_and_handles_unanswerable(temp_db_path, sample_df):
    conn = sqlite3.connect(temp_db_path)
    try:
        sample_df.to_sql("orders", conn, if_exists="replace", index=False)
    finally:
        conn.close()

    captured: dict = {}

    class GlossaryLLM(FakeLLM):
        def generate_sql(self, question, schema_text, glossary_text=None):
            captured["glossary_text"] = glossary_text
            return self._sql

    eng = QueryEngine(
        db_path=temp_db_path,
        enable_cache=False,
        enable_log=False,
        glossary_text="- 有效GMV: amount总和",
    )
    eng.llm = GlossaryLLM("-- UNANSWERABLE: 表中缺少广告ROI字段")
    try:
        res = eng.ask("广告ROI是多少？", max_retries=2)
    finally:
        eng.close()

    assert captured["glossary_text"] == "- 有效GMV: amount总和"
    assert res["valid"] is False
    assert res["error_code"] == "UNANSWERABLE_QUESTION"
    assert "广告ROI" in res["error"]
    assert res["retries"] == 0
    assert eng.llm.fix_calls == []


def test_leading_comment_select_not_treated_as_unanswerable(temp_db_path, sample_df):
    conn = sqlite3.connect(temp_db_path)
    try:
        sample_df.to_sql("orders", conn, if_exists="replace", index=False)
    finally:
        conn.close()

    eng = QueryEngine(db_path=temp_db_path, enable_cache=False, enable_log=False)
    eng.llm = FakeLLM("-- UNANSWERABLE: false alarm\nSELECT COUNT(*) FROM orders")
    try:
        res = eng.ask("订单总数")
    finally:
        eng.close()

    assert res["valid"] is True
    assert res["error"] is None


def test_v1_query_returns_422_for_unanswerable(api_test_client, monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import create_app

    client = api_test_client()
    with client:
        pass  # 初始化库表与 key

    import api.services as services_module

    class UnansEngine:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question, clean_result, max_retries):
            return {
                "question": question,
                "sql": "-- UNANSWERABLE: 缺少采购成本字段",
                "data": None,
                "row_count": 0,
                "execution_time": 0.01,
                "valid": False,
                "error": "当前数据表无法回答该问题: 缺少采购成本字段",
                "error_code": "UNANSWERABLE_QUESTION",
                "retries": 0,
                "from_cache": False,
            }

    monkeypatch.setattr(services_module, "QueryEngine", UnansEngine)
    app = create_app()
    with TestClient(app, headers={"X-API-Key": client.key}) as c2:
        resp = c2.post("/api/v1/query", json={"question": "采购利润率是多少？"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "UNANSWERABLE_QUESTION"
    assert "缺少采购成本字段" in body["message"]


def test_health_recognizes_llm_api_key(tmp_path, monkeypatch):
    db = str(tmp_path / "h.db")
    conn = sqlite3.connect(db)
    try:
        pd.DataFrame({"a": [1]}).to_sql("orders", conn, if_exists="replace", index=False)
    finally:
        conn.close()

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "generic_key")
    svc = DataQueryService(db)
    h = svc.health()
    assert h["llm_configured"] is True
    assert h["status"] == "ok"
