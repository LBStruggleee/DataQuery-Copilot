"""OPT-02 sql_guard 单元测试。"""

from typing import ClassVar

import pytest

from src.llm_client import LLMClient
from src.sql_guard import check_read_query, check_schema_names


class TestCheckReadQuery:
    """AST 只读安全校验。"""

    @pytest.mark.parametrize("sql", [
        "SELECT * FROM orders",
        "SELECT category, SUM(amount) AS total FROM orders GROUP BY category",
        "WITH cte AS (SELECT order_id, amount FROM orders) SELECT * FROM cte",
        "SELECT 1 UNION SELECT 2",
        "SELECT 'DROP TABLE orders' AS txt FROM orders",
        'SELECT "delete" FROM orders',
        "SELECT created_at FROM orders;",
        "SELECT * FROM orders;\n-- 说明：尾随注释不应被误判为多语句",
    ])
    def test_allows_safe_read_queries(self, sql):
        res = check_read_query(sql)
        assert res.valid is True
        assert res.is_security_violation is False
        assert res.statement is not None

    @pytest.mark.parametrize("sql", [
        "",
        "   ",
        "INSERT INTO orders VALUES (1, 'a')",
        "UPDATE orders SET amount = 0",
        "DELETE FROM orders",
        "DROP TABLE orders",
        "CREATE TABLE x (id INT)",
        "ALTER TABLE orders ADD COLUMN x INT",
        "PRAGMA journal_mode=WAL",
        "ATTACH DATABASE 'evil.db' AS evil",
        "DETACH DATABASE evil",
        "SELECT * FROM orders; DROP TABLE orders",
        "SELECT 1; SELECT 2",
        "WITH x AS (INSERT INTO orders VALUES (1) RETURNING *) SELECT * FROM x",
        "SELECT load_extension('/tmp/evil.so')",
    ])
    def test_blocks_unsafe_or_multi_statement_queries(self, sql):
        res = check_read_query(sql)
        assert res.valid is False
        assert res.is_security_violation is True

    def test_syntax_error_select_is_recoverable(self):
        """单纯 SELECT 语法错（非写操作/多语句）标记为可修正，不直接当成安全违规。"""
        res = check_read_query("SELECT * FROM orders WHERE amount >")
        assert res.valid is False
        assert res.is_security_violation is False

    def test_llm_client_flag_fallback_to_regex(self, monkeypatch):
        """DQC_SQLGLOT_GUARD_ENABLED=0 时回退正则校验。"""
        monkeypatch.setenv("DQC_SQLGLOT_GUARD_ENABLED", "0")
        client = LLMClient(api_key="test_key")
        assert client.validate_sql("SELECT * FROM orders") is True
        assert client.validate_sql("DROP TABLE orders") is False
        assert client.validate_sql("SELECT load_extension('x')") is True  # 旧正则无法拦


class TestCheckSchemaNames:
    """执行前表名/列名幻觉检查与拼写纠错建议。"""

    COLS: ClassVar[dict[str, list[str]]] = {
        "orders": ["order_id", "order_date", "category", "amount", "region"]
    }

    def test_valid_columns_pass(self):
        stmt = check_read_query(
            "SELECT o.category, SUM(o.amount) AS total FROM orders o GROUP BY o.category ORDER BY total DESC"
        ).statement
        assert stmt is not None
        assert check_schema_names(stmt, self.COLS, allowed_tables=("orders",)) == []

    def test_unknown_qualified_column_suggests_close_match(self):
        stmt = check_read_query("SELECT o.amnt FROM orders o").statement
        assert stmt is not None
        problems = check_schema_names(stmt, self.COLS, allowed_tables=("orders",))
        assert len(problems) == 1
        assert "no such column: o.amnt" in problems[0]
        assert "did you mean: amount" in problems[0]

    def test_unknown_unqualified_column_suggests_close_match(self):
        stmt = check_read_query("SELECT regon FROM orders").statement
        assert stmt is not None
        problems = check_schema_names(stmt, self.COLS, allowed_tables=("orders",))
        assert len(problems) == 1
        assert "no such column: regon" in problems[0]
        assert "region" in problems[0]

    def test_cte_unqualified_column_not_false_positive(self):
        """存在 CTE 时保守跳过非限定列检查，避免将中间结果列误判为幻觉。"""
        stmt = check_read_query(
            "WITH agg AS (SELECT category, SUM(amount) AS gmv FROM orders GROUP BY category) "
            "SELECT category, gmv FROM agg"
        ).statement
        assert stmt is not None
        assert check_schema_names(stmt, self.COLS, allowed_tables=("orders",)) == []

    def test_disallowed_table_blocked_with_clear_error(self):
        stmt = check_read_query("SELECT key_hash FROM api_keys").statement
        assert stmt is not None
        problems = check_schema_names(stmt, self.COLS, allowed_tables=("orders",))
        assert any("api_keys" in p and "拒绝" in p for p in problems)
