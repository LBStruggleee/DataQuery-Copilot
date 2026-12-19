"""OPT-17 read-only connector abstraction & security tests."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from src.connectors import (
    BaseConnector,
    ReadOnlyMySQLConnector,
    ReadOnlyPostgresConnector,
    SQLiteConnector,
    _validate_connector_sql,
    create_connector,
)


class FakeCursor:
    def __init__(
        self,
        responses: list[tuple[list[tuple[str]], list[tuple[Any, ...]]]] | None = None,
    ):
        self.executed: list[tuple[str, Any]] = []
        self.fetchmany_limits: list[int] = []
        self.closed = False
        self.description: list[tuple[str]] | None = None
        self._rows: list[tuple[Any, ...]] = []
        self._responses = list(responses or [])

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        upper = sql.strip().upper()
        if upper.startswith("SET "):
            self.description = None
            self._rows = []
            return
        if self._responses:
            cols, rows = self._responses.pop(0)
            self.description = cols
            self._rows = rows
        else:
            self.description = [("id",), ("amount",)]
            self._rows = [(1, 10.5), (2, 20.0), (3, 30.0)]

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        self.fetchmany_limits.append(size)
        return self._rows[:size]

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(
        self,
        responses: list[tuple[list[tuple[str]], list[tuple[Any, ...]]]] | None = None,
    ):
        self.cursors: list[FakeCursor] = []
        self.rollback_count = 0
        self.closed = False
        self._responses = list(responses or [])

    def cursor(self) -> FakeCursor:
        cur = FakeCursor(self._responses)
        self._responses = []
        self.cursors.append(cur)
        return cur

    def rollback(self) -> None:
        self.rollback_count += 1

    def close(self) -> None:
        self.closed = True


def _seed_sqlite_db(path: Path) -> str:
    db_path = str(path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE orders (order_id INTEGER, category TEXT, amount REAL)"
        )
        conn.execute("CREATE TABLE secrets (id INTEGER, token TEXT)")
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(1, "电子产品", 100.0), (2, "食品饮料", 50.0), (3, "图书文具", 80.0)],
        )
        conn.execute("INSERT INTO secrets VALUES (1, 'top-secret')")
        conn.commit()
    finally:
        conn.close()
    return db_path


class TestValidateConnectorSQL:
    @pytest.mark.parametrize(
        "dialect,sql",
        [
            ("sqlite", "DELETE FROM orders"),
            ("sqlite", "SELECT * FROM orders; DROP TABLE orders"),
            ("sqlite", "SELECT load_extension('evil.so')"),
            ("postgres", "INSERT INTO orders VALUES (1, 'a', 10)"),
            ("postgres", "UPDATE orders SET amount = 0"),
            ("postgres", "CREATE TABLE x (id INT)"),
            ("postgres", "SELECT * FROM orders FOR UPDATE"),
            ("postgres", "SELECT pg_sleep(5)"),
            ("postgres", "SELECT pg_read_file('/etc/passwd')"),
            ("postgres", "SELECT dblink('host=evil', 'SELECT 1')"),
            ("mysql", "TRUNCATE TABLE orders"),
            ("mysql", "SELECT * FROM orders LOCK IN SHARE MODE"),
            ("mysql", "SELECT sleep(10)"),
            ("mysql", "SELECT benchmark(100000, MD5('x'))"),
            ("mysql", "SELECT load_file('/etc/passwd')"),
            ("postgres", ""),
        ],
    )
    def test_rejects_unsafe_statements(self, dialect: str, sql: str):
        with pytest.raises(PermissionError):
            _validate_connector_sql(sql, dialect=dialect)

    def test_table_allowlist_and_cte_subquery_aliases(self):
        # 允许 CTE 和子查询别名
        _validate_connector_sql(
            "WITH cte AS (SELECT order_id, amount FROM orders) "
            "SELECT * FROM (SELECT * FROM cte) sub WHERE amount > 10",
            dialect="postgres",
            allowed_tables=["orders"],
        )
        # 允许显式 schema.table 白名单匹配
        _validate_connector_sql(
            "SELECT * FROM public.orders",
            dialect="postgres",
            allowed_tables=["public.orders"],
        )
        # 拒绝白名单之外的表（JOIN、子查询、不同 schema）
        for bad_sql in (
            "SELECT * FROM secrets",
            "SELECT * FROM orders o JOIN secrets s ON o.order_id = s.id",
            "SELECT * FROM orders WHERE order_id IN (SELECT id FROM secrets)",
            "SELECT * FROM private.orders",
        ):
            with pytest.raises(PermissionError, match="白名单"):
                _validate_connector_sql(bad_sql, dialect="postgres", allowed_tables=["orders"])


class TestSQLiteConnector:
    def test_list_schema_query_and_context_manager(self, tmp_path: Path):
        db_path = _seed_sqlite_db(tmp_path / "shop.db")
        with SQLiteConnector(db_path=db_path) as conn:
            assert isinstance(conn, BaseConnector)
            assert conn.dialect == "sqlite"
            assert conn.list_tables() == ["orders", "secrets"]
            info = conn.get_table_info("orders")
            assert info["table_name"] == "orders"
            assert [c["name"] for c in info["columns"]] == ["order_id", "category", "amount"]

            df = conn.execute_readonly_query(
                "SELECT order_id, amount FROM orders ORDER BY order_id",
                allowed_tables=["orders"],
                max_rows=2,
                timeout=5.0,
            )
            assert len(df) == 2
            assert list(df["order_id"]) == [1, 2]

            with pytest.raises(PermissionError):
                conn.execute_readonly_query(
                    "SELECT * FROM secrets",
                    allowed_tables=["orders"],
                )

            with pytest.raises(PermissionError):
                conn.execute_readonly_query("DROP TABLE orders")

            with pytest.raises(ValueError):
                conn.execute_readonly_query("SELECT 1", max_rows=0)

            with pytest.raises(ValueError):
                conn.execute_readonly_query("SELECT 1", timeout=0)


class TestReadOnlyPostgresConnector:
    def test_readonly_session_timeout_and_bounded_fetchmany(self):
        fake_conn = FakeConnection()
        conn = ReadOnlyPostgresConnector(
            "postgresql://user:pass@localhost:5432/analytics",
            connection_factory=lambda dsn: fake_conn,
        )
        assert conn.dialect == "postgres"

        df = conn.execute_readonly_query(
            "WITH recent AS (SELECT id, amount FROM orders) SELECT * FROM recent",
            allowed_tables=["orders"],
            max_rows=2,
            timeout=5.0,
        )
        assert len(df) == 2
        assert list(df.columns) == ["id", "amount"]

        cur = fake_conn.cursors[0]
        assert cur.executed[0][0] == "SET TRANSACTION READ ONLY"
        assert cur.executed[1][0] == "SET LOCAL statement_timeout = 5000"
        assert "WITH recent" in cur.executed[2][0]
        assert cur.fetchmany_limits == [2]
        assert cur.closed is True
        assert fake_conn.rollback_count == 1

        # 校验失败不应触碰数据库游标
        with pytest.raises(PermissionError):
            conn.execute_readonly_query("SELECT * FROM orders FOR UPDATE")
        assert len(fake_conn.cursors) == 1

        conn.close()
        assert fake_conn.closed is True

    def test_list_tables_and_get_table_info(self):
        fake_conn = FakeConnection(
            responses=[
                ([("table_name",)], [("orders",), ("users",)]),
            ]
        )
        conn = ReadOnlyPostgresConnector(
            "postgresql://localhost/db",
            schema="public",
            connection_factory=lambda: fake_conn,
        )
        assert conn.list_tables() == ["orders", "users"]
        assert fake_conn.cursors[0].executed[-1][1] == ("public",)

        fake_conn._responses = [
            ([("column_name",), ("data_type",)], [("id", "bigint"), ("amount", "numeric")]),
        ]
        info = conn.get_table_info("public.orders")
        assert info == {
            "table_name": "public.orders",
            "columns": [
                {"name": "id", "type": "bigint"},
                {"name": "amount", "type": "numeric"},
            ],
        }
        assert fake_conn.cursors[1].executed[-1][1] == ("public", "orders")

        with pytest.raises(ValueError):
            conn.get_table_info("orders; DROP TABLE users")

    def test_missing_driver_raises_helpful_import_error(self, monkeypatch):
        real_import = importlib.import_module

        def fake_import(name: str, *args: Any, **kwargs: Any):
            if name == "psycopg":
                raise ImportError("No module named 'psycopg'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(importlib, "import_module", fake_import)
        with pytest.raises(ImportError, match=r'pip install -e "\.\[postgres\]"'):
            ReadOnlyPostgresConnector("postgresql://localhost/analytics")


class TestReadOnlyMySQLConnector:
    def test_readonly_session_timeout_and_bounded_fetchmany(self):
        fake_conn = FakeConnection()
        conn = ReadOnlyMySQLConnector(
            "mysql://user:pass@localhost:3306/shop",
            connection_factory=lambda dsn: fake_conn,
        )
        assert conn.dialect == "mysql"
        assert conn.database == "shop"

        df = conn.execute_readonly_query(
            "SELECT id, amount FROM orders",
            allowed_tables=["orders"],
            max_rows=1,
            timeout=3.0,
        )
        assert len(df) == 1
        cur = fake_conn.cursors[0]
        assert cur.executed[0][0] == "SET SESSION TRANSACTION READ ONLY"
        assert cur.executed[1][0] == "SET SESSION MAX_EXECUTION_TIME = 3000"
        assert cur.fetchmany_limits == [1]
        assert cur.closed is True
        assert fake_conn.rollback_count == 1

        fake_conn._responses = [([("table_name",)], [("orders",)])]
        assert conn.list_tables() == ["orders"]
        assert fake_conn.cursors[1].executed[-1][1] == ("shop",)

        fake_conn._responses = [([("column_name",), ("data_type",)], [("id", "int")])]
        info = conn.get_table_info("orders")
        assert info["columns"] == [{"name": "id", "type": "int"}]

        conn.close()
        assert fake_conn.closed is True

    def test_missing_driver_raises_helpful_import_error(self, monkeypatch):
        real_import = importlib.import_module

        def fake_import(name: str, *args: Any, **kwargs: Any):
            if name == "pymysql":
                raise ImportError("No module named 'pymysql'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(importlib, "import_module", fake_import)
        with pytest.raises(ImportError, match=r'pip install -e "\.\[mysql\]"'):
            ReadOnlyMySQLConnector("mysql://localhost/shop")


class TestCreateConnector:
    def test_dispatch_sqlite_postgres_mysql_and_errors(self, tmp_path: Path):
        db_path = _seed_sqlite_db(tmp_path / "local.db")
        sqlite_uri = f"sqlite:///{db_path.replace(chr(92), '/')}"

        with create_connector(sqlite_uri) as c1:
            assert isinstance(c1, SQLiteConnector)
            assert c1.list_tables() == ["orders", "secrets"]

        with create_connector(db_path) as c2:
            assert isinstance(c2, SQLiteConnector)

        pg = create_connector(
            "postgres://localhost/db",
            connection_factory=lambda: FakeConnection(),
        )
        assert isinstance(pg, ReadOnlyPostgresConnector)

        pg2 = create_connector(
            "postgresql://localhost/db",
            connection_factory=lambda: FakeConnection(),
        )
        assert isinstance(pg2, ReadOnlyPostgresConnector)

        my = create_connector(
            "mysql://localhost/shop",
            connection_factory=lambda: FakeConnection(),
        )
        assert isinstance(my, ReadOnlyMySQLConnector)

        with pytest.raises(ValueError):
            create_connector("")

        with pytest.raises(ValueError):
            create_connector("oracle://localhost/xe")
