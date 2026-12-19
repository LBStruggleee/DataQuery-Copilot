"""Tests for Phase 6 (OPT-15) dashboard store and deterministic refresh."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from src.dashboard_store import (
    add_widget,
    create_dashboard,
    delete_dashboard,
    delete_widget,
    get_dashboard,
    init_dashboard_tables,
    list_dashboards,
    refresh_dashboard,
    refresh_widget,
)


def _seed_sales_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE sales (id INTEGER PRIMARY KEY, region TEXT, order_date TEXT, amount REAL)"
        )
        conn.execute("CREATE TABLE secret_notes (id INTEGER PRIMARY KEY, note TEXT)")
        conn.executemany(
            "INSERT INTO sales (region, order_date, amount) VALUES (?, ?, ?)",
            [
                ("East", "2025-01-01", 100.5),
                ("West", "2025-01-02", 200.25),
                ("North", "2025-01-03", 150.0),
                ("South", "2025-01-04", None),
            ],
        )
        conn.execute("INSERT INTO secret_notes (note) VALUES ('top secret')")
        conn.commit()
    finally:
        conn.close()


def test_dashboard_crud_and_cascade_delete(tmp_path: Path) -> None:
    db_path = str(tmp_path / "dash.db")
    _seed_sales_db(Path(db_path))

    # Idempotent init
    init_dashboard_tables(db_path)
    init_dashboard_tables(db_path)

    dash = create_dashboard(db_path, "销售总览", "核心指标看板")
    assert dash["id"].startswith("dash_")
    assert dash["name"] == "销售总览"
    assert dash["widget_count"] == 0

    with pytest.raises(ValueError):
        create_dashboard(db_path, "   ")

    w1 = add_widget(
        db_path,
        dash["id"],
        title="第二张图",
        question="按区域汇总",
        sql_text="SELECT region, SUM(amount) AS total FROM sales GROUP BY region ORDER BY region",
        dataset_ids=["ds_sales"],
        table_names=["sales"],
        chart_hint="bar",
        position=2,
    )
    w2 = add_widget(
        db_path,
        dash["id"],
        title="第一张图",
        question="按日期趋势",
        sql_text="SELECT order_date, amount FROM sales ORDER BY order_date",
        dataset_ids=["ds_sales"],
        table_names=["sales"],
        chart_hint="line",
        position=0,
    )
    w3 = add_widget(
        db_path,
        dash["id"],
        title="自动排序图",
        question="总行数",
        sql_text="SELECT COUNT(*) AS cnt FROM sales",
        dataset_ids=["ds_sales"],
        table_names=["sales"],
    )
    assert w3["position"] == 3

    listed = list_dashboards(db_path)
    assert len(listed) == 1
    assert listed[0]["widget_count"] == 3

    fetched = get_dashboard(db_path, dash["id"])
    assert fetched is not None
    assert [w["id"] for w in fetched["widgets"]] == [w2["id"], w1["id"], w3["id"]]

    assert delete_widget(db_path, dash["id"], w3["id"]) is True
    assert delete_widget(db_path, dash["id"], w3["id"]) is False
    assert get_dashboard(db_path, dash["id"])["widget_count"] == 2  # type: ignore[index]

    assert delete_dashboard(db_path, dash["id"]) is True
    assert delete_dashboard(db_path, dash["id"]) is False
    assert get_dashboard(db_path, dash["id"]) is None
    assert list_dashboards(db_path) == []

    # Verify widgets were cascaded
    conn = sqlite3.connect(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM dashboard_widgets").fetchone()[0]
    finally:
        conn.close()
    assert cnt == 0


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "DELETE FROM sales",
        "DROP TABLE sales",
        "UPDATE sales SET amount = 0",
        "INSERT INTO sales (region, order_date, amount) VALUES ('X', '2025-01-05', 1)",
        "PRAGMA table_info(sales)",
        "SELECT 1; DROP TABLE sales",
    ],
)
def test_add_widget_rejects_non_readonly_sql(tmp_path: Path, bad_sql: str) -> None:
    db_path = str(tmp_path / "dash.db")
    dash = create_dashboard(db_path, "安全测试")

    with pytest.raises(ValueError):
        add_widget(
            db_path,
            dash["id"],
            title="非法SQL",
            question="测试",
            sql_text=bad_sql,
            dataset_ids=["ds_sales"],
            table_names=["sales"],
        )


def test_add_widget_validates_dashboard_and_table_names(tmp_path: Path) -> None:
    db_path = str(tmp_path / "dash.db")
    with pytest.raises(ValueError, match="看板不存在"):
        add_widget(
            db_path,
            "dash_missing",
            title="T",
            question="Q",
            sql_text="SELECT 1",
            dataset_ids=[],
            table_names=[],
        )

    dash = create_dashboard(db_path, "D")
    with pytest.raises(ValueError):
        add_widget(
            db_path,
            dash["id"],
            title="T",
            question="Q",
            sql_text="SELECT 1",
            dataset_ids=[],
            table_names=["bad;table"],
        )


def test_refresh_widget_happy_truncation_and_json_safe(tmp_path: Path) -> None:
    db_path = str(tmp_path / "dash.db")
    _seed_sales_db(Path(db_path))

    dash = create_dashboard(db_path, "刷新看板")
    w_bar = add_widget(
        db_path,
        dash["id"],
        title="区域销售",
        question="按区域汇总",
        sql_text="SELECT region, SUM(amount) AS total FROM sales GROUP BY region ORDER BY region",
        dataset_ids=["ds_sales"],
        table_names=["sales"],
    )
    w_line = add_widget(
        db_path,
        dash["id"],
        title="日期趋势",
        question="按日期趋势",
        sql_text=(
            "SELECT order_date, amount FROM sales "
            "WHERE amount IS NOT NULL ORDER BY order_date"
        ),
        dataset_ids=["ds_sales"],
        table_names=["sales"],
    )

    refreshed_bar = refresh_widget(db_path, w_bar, max_rows=2)
    assert refreshed_bar["error"] is None
    assert refreshed_bar["row_count"] == 2
    assert refreshed_bar["truncated"] is True
    assert refreshed_bar["columns"] == ["region", "total"]
    assert refreshed_bar["chart_hint"] == "bar"
    assert isinstance(refreshed_bar["execution_time"], float)

    # Exact match max_rows == row_count -> not truncated
    refreshed_exact = refresh_widget(db_path, w_line, max_rows=3)
    assert refreshed_exact["error"] is None
    assert refreshed_exact["row_count"] == 3
    assert refreshed_exact["truncated"] is False
    assert refreshed_exact["chart_hint"] == "line"

    # Full dashboard refresh returns ordered widgets without any LLM calls
    with patch("src.llm_client.LLMClient", side_effect=AssertionError("LLM must not be called")):
        result = refresh_dashboard(db_path, dash["id"], max_rows=10)
    assert result is not None
    assert result["dashboard_id"] == dash["id"]
    assert result["name"] == "刷新看板"
    assert result["refreshed_at"]
    assert [w["widget_id"] for w in result["widgets"]] == [w_bar["id"], w_line["id"]]
    assert refresh_dashboard(db_path, "dash_nonexistent") is None

    # JSON-safe serialization for NaN / Inf / Timestamp
    fake_df = pd.DataFrame(
        {
            "ts": [pd.Timestamp("2025-01-01 10:00:00"), pd.Timestamp("2025-01-02 10:00:00")],
            "val": [float("nan"), math.inf],
        }
    )
    class _FakeLoader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute_query(self, sql, max_rows, allowed_tables):
            return fake_df

    with patch("src.dashboard_store.DataLoader", return_value=_FakeLoader()):
        safe = refresh_widget(
            db_path,
            {"id": "w_nan", "title": "NaN", "sql_text": "SELECT 1", "table_names": []},
        )
    assert safe["error"] is None
    assert safe["rows"][0]["val"] is None
    assert safe["rows"][1]["val"] is None
    assert safe["rows"][0]["ts"] == "2025-01-01T10:00:00"


def test_refresh_widget_enforces_guard_and_allowlist(tmp_path: Path) -> None:
    db_path = str(tmp_path / "dash.db")
    _seed_sales_db(Path(db_path))

    # Tampered non-read-only SQL rejected before execution
    bad_res = refresh_widget(
        db_path,
        {
            "id": "w_bad",
            "title": "tampered",
            "sql_text": "DELETE FROM sales",
            "table_names": ["sales"],
        },
    )
    assert bad_res["error"] is not None
    assert bad_res["rows"] == []

    # Valid SELECT referencing non-allowlisted table blocked by SQLite set_authorizer
    unauth_res = refresh_widget(
        db_path,
        {
            "id": "w_unauth",
            "title": "unauth",
            "sql_text": "SELECT note FROM secret_notes",
            "table_names": ["sales"],
        },
    )
    assert unauth_res["error"] is not None
    assert "secret_notes" in unauth_res["error"] or "白名单" in unauth_res["error"]
    assert unauth_res["rows"] == []

    # Ensure sales table is untouched
    conn = sqlite3.connect(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
    finally:
        conn.close()
    assert cnt == 4
