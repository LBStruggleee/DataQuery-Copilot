"""只读数据库连接器抽象层（OPT-17）。

统一封装 SQLite / PostgreSQL / MySQL 只读访问：
- 强制所有查询在目标方言下通过 sqlglot AST 只读校验与危险函数/锁节点拦截；
- 传入 allowed_tables 时执行静态表白名单校验（排除 CTE 与子查询别名）；
- 远端连接器使用惰性驱动导入并支持 injectable connection_factory 离线测试；
- 强制会话级只读、statement timeout 与 fetchmany(max_rows) 有界物化。
"""

from __future__ import annotations

import importlib
import inspect
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import Self
from urllib.parse import unquote, urlparse

import pandas as pd
from sqlglot import exp

from src.data_loader import DataLoader
from src.sql_guard import check_read_query

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONNECTOR_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "load_extension",
        "fts3_tokenizer",
        "writefile",
        "edit",
        # PostgreSQL 危险/副作用函数
        "pg_sleep",
        "pg_sleep_for",
        "pg_sleep_until",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "lo_import",
        "lo_export",
        "dblink",
        "dblink_exec",
        "set_config",
        # MySQL 危险/副作用函数
        "sleep",
        "benchmark",
        "load_file",
        "sys_exec",
        "sys_eval",
    }
)


def _validate_identifier(name: str, label: str = "标识符") -> str:
    if not isinstance(name, str) or not _IDENT_RE.fullmatch(name):
        raise ValueError(f"非法{label}（仅允许字母/数字/下划线且不以数字开头）: {name!r}")
    return name


def _validate_table_ref(table_name: str, default_schema: str | None = None) -> tuple[str | None, str]:
    """校验表名或 schema.table 引用，返回 (schema, table)。"""
    if not isinstance(table_name, str) or not table_name.strip():
        raise ValueError(f"非法表名: {table_name!r}")
    parts = table_name.split(".")
    if len(parts) == 1:
        return default_schema, _validate_identifier(parts[0], "表名")
    if len(parts) == 2:
        return (
            _validate_identifier(parts[0], "Schema 名"),
            _validate_identifier(parts[1], "表名"),
        )
    raise ValueError(f"非法表名格式（最多允许 schema.table）: {table_name!r}")


def _function_name(func: exp.Func) -> str:
    name = func.name if isinstance(func, exp.Anonymous) else func.sql_name()
    return (name or "").lower()


def _validate_connector_sql(
    sql: str,
    dialect: str,
    allowed_tables: Sequence[str] | None = None,
) -> exp.Expr:
    """在目标方言下执行严格 AST 只读校验与静态表白名单校验。"""
    guard = check_read_query(sql, dialect=dialect)
    if not guard.valid or guard.statement is None:
        detail = "; ".join(guard.problems) or "SQL 校验失败"
        raise PermissionError(f"只读安全校验拒绝 ({dialect}): {detail}")

    statement = guard.statement

    # 额外检查连接器级危险函数及显式锁子句（如 FOR UPDATE / LOCK IN SHARE MODE）
    extra_problems: list[str] = []
    for node in statement.walk():
        if isinstance(node, exp.Lock):
            extra_problems.append("禁止在只读查询中使用行锁/表锁子句 (LOCK / FOR UPDATE)")
        elif isinstance(node, exp.Func):
            fname = _function_name(node)
            if fname in _CONNECTOR_FORBIDDEN_FUNCTIONS:
                extra_problems.append(f"禁止调用危险函数 {fname}()")
    if extra_problems:
        raise PermissionError(
            f"只读安全校验拒绝 ({dialect}): {'; '.join(dict.fromkeys(extra_problems))}"
        )

    if allowed_tables is not None:
        allowed_set = {str(t).strip().lower() for t in allowed_tables if str(t).strip()}
        derived = {
            cte.alias_or_name.lower()
            for cte in statement.find_all(exp.CTE)
            if cte.alias_or_name
        }
        derived |= {
            sq.alias.lower()
            for sq in statement.find_all(exp.Subquery)
            if sq.alias
        }

        disallowed: list[str] = []
        for table in statement.find_all(exp.Table):
            name = (table.name or "").strip()
            if not name:
                continue
            name_lower = name.lower()
            db_lower = (table.db or "").strip().lower()
            if not db_lower and name_lower in derived:
                continue
            full_name = f"{db_lower}.{name_lower}" if db_lower else name_lower
            if db_lower:
                if full_name not in allowed_set:
                    disallowed.append(full_name)
            elif name_lower not in allowed_set:
                disallowed.append(name)

        if disallowed:
            unique_denied = sorted(dict.fromkeys(disallowed))
            raise PermissionError(
                f"SQL 被拒绝：引用了表白名单之外的表 {unique_denied}，"
                f"本次查询仅允许访问表 {sorted(allowed_set)}"
            )

    return statement


def _invoke_connection_factory(factory: Callable[..., Any], dsn: str) -> Any:
    """兼容无参 lambda: conn 与单参 factory(dsn) / psycopg.connect。"""
    try:
        sig = inspect.signature(factory)
    except (TypeError, ValueError):
        return factory(dsn)

    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if not positional and not has_varargs:
        return factory()
    return factory(dsn)


def _cursor_columns(cursor: Any) -> list[str]:
    desc = getattr(cursor, "description", None)
    if not desc:
        return []
    cols: list[str] = []
    for item in desc:
        cols.append(str(item.name if hasattr(item, "name") else item[0]))
    return cols


def _validate_limits(max_rows: int, timeout: float) -> tuple[int, float]:
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 1:
        raise ValueError(f"max_rows 必须为正整数，当前为: {max_rows!r}")
    if timeout <= 0:
        raise ValueError(f"timeout 必须为正数，当前为: {timeout!r}")
    return max_rows, float(timeout)


def _import_optional_driver(module_name: str, extra_name: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise ImportError(
            f"缺少可选数据库驱动 '{module_name}'，请运行: pip install -e \".[{extra_name}]\""
        ) from exc


class BaseConnector(ABC):
    """只读数据库连接器抽象基类。"""

    @property
    @abstractmethod
    def dialect(self) -> str:
        """返回 sqlglot 目标方言名称（sqlite / postgres / mysql）。"""

    @abstractmethod
    def list_tables(self) -> list[str]:
        """列出可查询的业务表名。"""

    @abstractmethod
    def get_table_info(self, table_name: str) -> dict[str, Any]:
        """返回表结构描述：{'table_name': ..., 'columns': [{'name': ..., 'type': ...}]}。"""

    @abstractmethod
    def execute_readonly_query(
        self,
        sql: str,
        allowed_tables: Sequence[str] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> pd.DataFrame:
        """执行受控只读 SQL 并返回有界 DataFrame。"""

    @abstractmethod
    def close(self) -> None:
        """释放底层连接资源。"""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class SQLiteConnector(BaseConnector):
    """基于现有 DataLoader 的本地 SQLite 只读连接器。"""

    def __init__(
        self,
        db_path: str = "data/query.db",
        max_rows: int = 10000,
        query_timeout: float = 10.0,
        loader: DataLoader | None = None,
    ):
        self._loader = (
            loader
            if loader is not None
            else DataLoader(db_path=db_path, max_rows=max_rows, query_timeout=query_timeout)
        )

    @property
    def dialect(self) -> str:
        return "sqlite"

    @property
    def loader(self) -> DataLoader:
        return self._loader

    def list_tables(self) -> list[str]:
        return self._loader.list_user_tables()

    def get_table_info(self, table_name: str) -> dict[str, Any]:
        return self._loader.get_table_info(table_name)

    def execute_readonly_query(
        self,
        sql: str,
        allowed_tables: Sequence[str] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> pd.DataFrame:
        limit, timeout_s = _validate_limits(max_rows, timeout)
        _validate_connector_sql(sql, self.dialect, allowed_tables=allowed_tables)

        prev_timeout = self._loader.query_timeout
        self._loader.query_timeout = timeout_s
        try:
            return self._loader.execute_query(
                sql,
                max_rows=limit,
                allowed_tables=allowed_tables,
            )
        finally:
            self._loader.query_timeout = prev_timeout

    def close(self) -> None:
        self._loader.close()


class ReadOnlyPostgresConnector(BaseConnector):
    """只读 PostgreSQL 连接器（psycopg 惰性导入，支持 connection_factory）。"""

    def __init__(
        self,
        dsn: str = "",
        *,
        schema: str = "public",
        max_rows: int = 10000,
        timeout: float = 10.0,
        connection_factory: Callable[..., Any] | None = None,
    ):
        self.dsn = dsn
        self.schema = _validate_identifier(schema, "Schema 名")
        self.max_rows, self.timeout = _validate_limits(max_rows, timeout)
        self._connection_factory = connection_factory
        self._driver: Any = None
        self._conn: Any = None

        if self._connection_factory is None:
            self._driver = _import_optional_driver("psycopg", "postgres")

    @property
    def dialect(self) -> str:
        return "postgres"

    def _get_conn(self) -> Any:
        if self._conn is None:
            if self._connection_factory is not None:
                self._conn = _invoke_connection_factory(self._connection_factory, self.dsn)
            else:
                if self._driver is None:
                    self._driver = _import_optional_driver("psycopg", "postgres")
                self._conn = self._driver.connect(self.dsn)
        return self._conn

    def _run_readonly_cursor(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> tuple[list[str], list[Any]]:
        limit, timeout_s = _validate_limits(max_rows, timeout)
        timeout_ms = max(1, int(timeout_s * 1000))
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
            if params is not None:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            columns = _cursor_columns(cursor)
            rows = cursor.fetchmany(limit) if columns else []
            return columns, list(rows)
        finally:
            if hasattr(cursor, "close"):
                cursor.close()
            if hasattr(conn, "rollback"):
                conn.rollback()

    def list_tables(self) -> list[str]:
        _, rows = self._run_readonly_cursor(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = %s AND table_type = 'BASE TABLE' "
            "ORDER BY table_name",
            params=(self.schema,),
            max_rows=self.max_rows,
            timeout=self.timeout,
        )
        return [str(r[0]) for r in rows]

    def get_table_info(self, table_name: str) -> dict[str, Any]:
        tbl_schema, tbl_name = _validate_table_ref(table_name, default_schema=self.schema)
        _, rows = self._run_readonly_cursor(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s "
            "ORDER BY ordinal_position",
            params=(tbl_schema, tbl_name),
            max_rows=self.max_rows,
            timeout=self.timeout,
        )
        return {
            "table_name": table_name,
            "columns": [{"name": str(r[0]), "type": str(r[1])} for r in rows],
        }

    def execute_readonly_query(
        self,
        sql: str,
        allowed_tables: Sequence[str] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> pd.DataFrame:
        limit, timeout_s = _validate_limits(max_rows, timeout)
        _validate_connector_sql(sql, self.dialect, allowed_tables=allowed_tables)
        columns, rows = self._run_readonly_cursor(
            sql,
            params=None,
            max_rows=limit,
            timeout=timeout_s,
        )
        return pd.DataFrame.from_records(rows, columns=columns)

    def close(self) -> None:
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            if hasattr(conn, "close"):
                conn.close()


class ReadOnlyMySQLConnector(BaseConnector):
    """只读 MySQL 连接器（pymysql 惰性导入，支持 connection_factory）。"""

    def __init__(
        self,
        dsn: str = "",
        *,
        database: str | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
        connection_factory: Callable[..., Any] | None = None,
    ):
        self.dsn = dsn
        self.max_rows, self.timeout = _validate_limits(max_rows, timeout)
        self._connection_factory = connection_factory
        self._driver: Any = None
        self._conn: Any = None

        parsed = urlparse(dsn) if dsn else None
        inferred_db = (parsed.path.lstrip("/") if parsed and parsed.path else "") or None
        raw_db = database if database is not None else inferred_db
        self.database = _validate_identifier(raw_db, "数据库名") if raw_db else None

        if self._connection_factory is None:
            self._driver = _import_optional_driver("pymysql", "mysql")

    @property
    def dialect(self) -> str:
        return "mysql"

    def _get_conn(self) -> Any:
        if self._conn is None:
            if self._connection_factory is not None:
                self._conn = _invoke_connection_factory(self._connection_factory, self.dsn)
            else:
                if self._driver is None:
                    self._driver = _import_optional_driver("pymysql", "mysql")
                parsed = urlparse(self.dsn)
                kwargs: dict[str, Any] = {
                    "host": parsed.hostname or "localhost",
                    "port": parsed.port or 3306,
                    "user": unquote(parsed.username) if parsed.username else None,
                    "password": unquote(parsed.password) if parsed.password else "",
                    "database": self.database,
                    "connect_timeout": max(1, int(self.timeout)),
                    "read_timeout": max(1, int(self.timeout)),
                }
                self._conn = self._driver.connect(**kwargs)
        return self._conn

    def _run_readonly_cursor(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> tuple[list[str], list[Any]]:
        limit, timeout_s = _validate_limits(max_rows, timeout)
        timeout_ms = max(1, int(timeout_s * 1000))
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SET SESSION TRANSACTION READ ONLY")
            cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}")
            if params is not None:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            columns = _cursor_columns(cursor)
            rows = cursor.fetchmany(limit) if columns else []
            return columns, list(rows)
        finally:
            if hasattr(cursor, "close"):
                cursor.close()
            if hasattr(conn, "rollback"):
                conn.rollback()

    def list_tables(self) -> list[str]:
        if self.database:
            sql = (
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE' "
                "ORDER BY table_name"
            )
            params: Sequence[Any] | None = (self.database,)
        else:
            sql = (
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE' "
                "ORDER BY table_name"
            )
            params = None
        _, rows = self._run_readonly_cursor(
            sql,
            params=params,
            max_rows=self.max_rows,
            timeout=self.timeout,
        )
        return [str(r[0]) for r in rows]

    def get_table_info(self, table_name: str) -> dict[str, Any]:
        tbl_schema, tbl_name = _validate_table_ref(table_name, default_schema=self.database)
        if tbl_schema:
            sql = (
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s "
                "ORDER BY ordinal_position"
            )
            params: Sequence[Any] = (tbl_schema, tbl_name)
        else:
            sql = (
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s "
                "ORDER BY ordinal_position"
            )
            params = (tbl_name,)
        _, rows = self._run_readonly_cursor(
            sql,
            params=params,
            max_rows=self.max_rows,
            timeout=self.timeout,
        )
        return {
            "table_name": table_name,
            "columns": [{"name": str(r[0]), "type": str(r[1])} for r in rows],
        }

    def execute_readonly_query(
        self,
        sql: str,
        allowed_tables: Sequence[str] | None = None,
        max_rows: int = 10000,
        timeout: float = 10.0,
    ) -> pd.DataFrame:
        limit, timeout_s = _validate_limits(max_rows, timeout)
        _validate_connector_sql(sql, self.dialect, allowed_tables=allowed_tables)
        columns, rows = self._run_readonly_cursor(
            sql,
            params=None,
            max_rows=limit,
            timeout=timeout_s,
        )
        return pd.DataFrame.from_records(rows, columns=columns)

    def close(self) -> None:
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            if hasattr(conn, "close"):
                conn.close()


def _parse_sqlite_uri(uri: str) -> str:
    raw = uri[len("sqlite:///") :]
    if raw == ":memory:":
        return ":memory:"
    # 兼容 POSIX 绝对路径 sqlite:////abs/path.db 与 Windows sqlite:///C:/path.db
    return unquote(raw)


def create_connector(uri: str, **kwargs: Any) -> BaseConnector:
    """根据 URI 或本地 SQLite 文件路径创建对应的只读连接器。"""
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError(f"数据库连接 URI 不能为空: {uri!r}")

    text = uri.strip()
    lower = text.lower()

    if lower.startswith(("postgresql://", "postgres://")):
        return ReadOnlyPostgresConnector(text, **kwargs)
    if lower.startswith(("mysql://", "mysql+pymysql://")):
        return ReadOnlyMySQLConnector(text, **kwargs)
    if lower.startswith("sqlite:///"):
        db_path = _parse_sqlite_uri(text)
        return SQLiteConnector(db_path=db_path, **kwargs)
    if "://" not in text and (
        lower.endswith((".db", ".sqlite", ".sqlite3")) or Path(text).exists()
    ):
        return SQLiteConnector(db_path=text, **kwargs)

    raise ValueError(
        f"不支持的数据库连接 URI: {uri!r}（仅支持 sqlite:///、.db/.sqlite 路径、postgresql://、mysql://）"
    )


__all__ = [
    "BaseConnector",
    "ReadOnlyMySQLConnector",
    "ReadOnlyPostgresConnector",
    "SQLiteConnector",
    "_validate_connector_sql",
    "create_connector",
]
