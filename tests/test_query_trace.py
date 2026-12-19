"""OPT-14 Prompt Verified Examples 注入、QueryEngine trace 及 MCP trace_summary 测试。"""

import sqlite3

import pandas as pd

from api.datasets import create_example, replace_glossary
from src.llm_client import LLMClient
from src.query_engine import QueryEngine


class _RecordingLLM:
    def __init__(self, sqls):
        self._sqls = list(sqls) if isinstance(sqls, list) else [sqls]
        self.generate_calls: list[dict] = []
        self.fix_calls: list[dict] = []

    def generate_sql(self, question, schema_text, glossary_text=None, examples_text=None):
        self.generate_calls.append(
            {
                "question": question,
                "glossary_text": glossary_text,
                "examples_text": examples_text,
            }
        )
        return self._sqls[0]

    def fix_sql(
        self,
        question,
        schema_text,
        failed_sql,
        error_msg,
        history=None,
        glossary_text=None,
        examples_text=None,
    ):
        self.fix_calls.append(
            {
                "failed_sql": failed_sql,
                "error_msg": error_msg,
                "glossary_text": glossary_text,
                "examples_text": examples_text,
            }
        )
        idx = min(len(self.fix_calls), len(self._sqls) - 1)
        return self._sqls[idx]

    def validate_sql(self, sql):
        return LLMClient(api_key="test").validate_sql(sql)


def _seed_orders(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        pd.DataFrame(
            {
                "order_id": [1, 2, 3],
                "category": ["电子产品", "食品饮料", "电子产品"],
                "amount": [100.0, 50.0, 200.0],
                "order_status": ["已完成", "已完成", "已取消"],
            }
        ).to_sql("orders", conn, if_exists="replace", index=False)
        conn.commit()
    finally:
        conn.close()


def test_llm_client_injects_verified_examples_block():
    client = LLMClient(api_key="test-key")
    prompt_without = client._build_system_prompt("Table orders (id, amount)")
    assert "VERIFIED EXAMPLES" not in prompt_without

    prompt_with = client._build_system_prompt(
        "Table orders (id, amount)",
        glossary_text="- 有效GMV: SUM(amount)",
        examples_text="- 问题: 总销售额\n  SQL: SELECT SUM(amount) FROM orders",
    )
    assert "业务口径与术语定义 (GLOSSARY)" in prompt_with
    assert "参考标准查询样例 (VERIFIED EXAMPLES):" in prompt_with
    assert "SELECT SUM(amount) FROM orders" in prompt_with


def test_query_engine_examples_toggle_and_trace_on_normal_and_cache_hit(
    temp_db_path, monkeypatch
):
    _seed_orders(temp_db_path)
    matched_g = [{"term": "有效GMV", "definition": "总额"}]
    matched_e = [{"id": "e1", "question": "总销售额", "sql_text": "SELECT SUM(amount) FROM orders"}]

    # 1. 默认启用 examples
    llm_on = _RecordingLLM("SELECT SUM(amount) AS total FROM orders")
    eng_on = QueryEngine(
        db_path=temp_db_path,
        enable_cache=True,
        enable_log=False,
        glossary_text="- 有效GMV: 总额",
        examples_text="- 问题: 总销售额\n  SQL: SELECT SUM(amount) FROM orders",
        matched_glossary=matched_g,
        matched_examples=matched_e,
    )
    eng_on.llm = llm_on
    try:
        r1 = eng_on.ask("查有效GMV")
        r2 = eng_on.ask("查有效GMV")
    finally:
        eng_on.close()

    assert llm_on.generate_calls[0]["examples_text"] is not None
    assert r1["from_cache"] is False
    assert r2["from_cache"] is True
    for res in (r1, r2):
        trace = res["trace"]
        assert set(trace.keys()) == {
            "matched_glossary",
            "matched_examples",
            "guard_events",
            "probe_events",
            "fanout_events",
            "stage_timings_ms",
        }
        assert trace["matched_glossary"] == matched_g
        assert trace["matched_examples"] == matched_e
        assert set(trace["stage_timings_ms"].keys()) == {
            "schema",
            "llm",
            "guard",
            "execute",
            "probe",
        }
    # 修改返回值不影响缓存内的 trace
    r1["trace"]["guard_events"].append({"stage": "mutated"})
    assert r2["trace"]["guard_events"] == []

    # 2. 通过环境变量 DQC_EXAMPLES_ENABLED=0 关闭 examples
    monkeypatch.setenv("DQC_EXAMPLES_ENABLED", "0")
    llm_off = _RecordingLLM("SELECT SUM(amount) AS total FROM orders")
    eng_off = QueryEngine(
        db_path=temp_db_path,
        enable_cache=False,
        enable_log=False,
        examples_text="- 问题: 总销售额\n  SQL: SELECT SUM(amount) FROM orders",
        matched_examples=matched_e,
    )
    eng_off.llm = llm_off
    try:
        r_off = eng_off.ask("查有效GMV")
    finally:
        eng_off.close()

    assert eng_off.enable_examples is False
    assert llm_off.generate_calls[0]["examples_text"] is None
    assert r_off["trace"]["matched_examples"] == []


def test_query_engine_trace_records_guard_and_probe_events(temp_db_path):
    _seed_orders(temp_db_path)

    # 1. 安全拦截记录 guard_events
    eng_rej = QueryEngine(db_path=temp_db_path, enable_cache=False, enable_log=False)
    eng_rej.llm = _RecordingLLM("DROP TABLE orders")
    try:
        res_rej = eng_rej.ask("删表")
    finally:
        eng_rej.close()
    assert res_rej["error_code"] == "SQL_REJECTED"
    assert len(res_rej["trace"]["guard_events"]) == 1
    assert res_rej["trace"]["guard_events"][0]["action"] == "blocked"

    # 2. 列名拼写错误触发 schema_check retry -> 记录 guard_events
    eng_fix = QueryEngine(db_path=temp_db_path, enable_cache=False, enable_log=False)
    eng_fix.llm = _RecordingLLM(
        ["SELECT amnt FROM orders", "SELECT amount FROM orders LIMIT 1"]
    )
    try:
        res_fix = eng_fix.ask("金额", max_retries=2)
    finally:
        eng_fix.close()
    assert res_fix["valid"] is True
    assert any(ev["stage"] == "schema_check" for ev in res_fix["trace"]["guard_events"])
    assert res_fix["trace"]["stage_timings_ms"]["llm"] >= 0.0
    assert res_fix["trace"]["stage_timings_ms"]["execute"] >= 0.0

    # 3. 空结果探针记录 probe_events
    eng_probe = QueryEngine(
        db_path=temp_db_path,
        enable_cache=False,
        enable_log=False,
        enable_empty_probe=True,
    )
    eng_probe.llm = _RecordingLLM(
        [
            "SELECT * FROM orders WHERE category = '电子'",
            "SELECT * FROM orders WHERE category = '电子产品'",
        ]
    )
    try:
        res_probe = eng_probe.ask("查电子品类", max_retries=2)
    finally:
        eng_probe.close()
    assert res_probe["valid"] is True
    assert res_probe["probed"] is True
    assert len(res_probe["trace"]["probe_events"]) == 1
    assert res_probe["trace"]["probe_events"][0]["outcome"] == "retried"


def test_mcp_ask_dataset_includes_trace_summary(tmp_path, monkeypatch):
    import mcp_server.server as srv

    db = str(tmp_path / "mcp_trace.db")
    _seed_orders(db)
    replace_glossary(
        db,
        "orders",
        [
            {"term": "已发布口径", "definition": "正式口径", "status": "published"},
            {"term": "草稿口径", "definition": "不应计入", "status": "draft"},
        ],
    )
    create_example(
        db,
        "各品类销售额是多少",
        "SELECT category, SUM(amount) FROM orders GROUP BY category",
        ["orders"],
        status="published",
    )

    seen_kwargs: dict = {}

    class TraceMockEngine:
        def __init__(self, **kwargs):
            seen_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question, clean_result=True, max_retries=2):
            return {
                "question": question,
                "sql": "SELECT category, SUM(amount) AS total FROM orders GROUP BY category",
                "data": pd.DataFrame({"category": ["电子产品"], "total": [300.0]}),
                "row_count": 1,
                "execution_time": 0.02,
                "valid": True,
                "error": None,
                "error_code": None,
                "retries": 0,
                "probed": False,
                "tables_used": ["orders"],
                "fanout_warning": None,
                "trace": {
                    "matched_glossary": seen_kwargs.get("matched_glossary", []),
                    "matched_examples": seen_kwargs.get("matched_examples", []),
                    "guard_events": [],
                    "probe_events": [],
                    "fanout_events": [],
                    "stage_timings_ms": {
                        "schema": 1.2,
                        "llm": 5.0,
                        "guard": 0.3,
                        "execute": 0.8,
                        "probe": 0.0,
                    },
                },
            }

    monkeypatch.setattr(srv, "QueryEngine", TraceMockEngine)
    res = srv.ask_dataset("统计各品类销售额", dataset_id="orders", db_path=db)

    assert res["valid"] is True
    assert "draft" not in (seen_kwargs.get("glossary_text") or "")
    assert "草稿口径" not in (seen_kwargs.get("glossary_text") or "")
    assert "SELECT category, SUM(amount)" in (seen_kwargs.get("examples_text") or "")
    assert res["trace_summary"] == {
        "matched_glossary_count": 1,
        "matched_examples_count": 1,
        "guard_events_count": 0,
        "probe_events_count": 0,
        "fanout_events_count": 0,
        "stage_timings_ms": {
            "schema": 1.2,
            "llm": 5.0,
            "guard": 0.3,
            "execute": 0.8,
            "probe": 0.0,
        },
    }
