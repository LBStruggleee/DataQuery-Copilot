"""Phase 6 (OPT-15): 已保存看板与确定性刷新存储层。

提供纯 Python + 本地 SQLite 的看板与组件 CRUD，以及零 LLM 调用的确定性刷新：
- 写入前与刷新前均通过 `src.sql_guard.check_read_query` 进行 AST 只读校验；
- 刷新执行通过 `DataLoader(db_path).execute_query(..., allowed_tables=...)`
  强制启用 SQLite `set_authorizer` 表白名单与行数/超时边界。
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import time
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from .data_loader import DataLoader
from .sql_guard import check_read_query
from .visualizer import Visualizer


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _to_json_scalar(val: Any) -> Any:
    """将 DataFrame 单元格转换为 JSON 安全标量。"""
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    if isinstance(val, (pd.Timestamp, datetime, date)):
        return val.isoformat()
    if isinstance(val, Decimal):
        fval = float(val)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(val, bool):
        return val
    if isinstance(val, float):
        return None if (math.isnan(val) or math.isinf(val)) else val
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(val, "item"):
        item = val.item()
        if isinstance(item, float) and (math.isnan(item) or math.isinf(item)):
            return None
        return item
    return val


def _validate_read_sql(sql_text: str) -> str:
    guard = check_read_query(sql_text)
    if not guard.valid:
        reason = "; ".join(guard.problems) or "仅允许只读 SELECT / WITH 查询"
        raise ValueError(f"SQL 未通过只读安全校验: {reason}")
    return sql_text.strip()


def _normalize_table_names(table_names: Sequence[str]) -> list[str]:
    if isinstance(table_names, (str, bytes)) or not isinstance(table_names, Sequence):
        raise TypeError("table_names 必须为表名序列")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in table_names:
        valid = DataLoader.validate_table_name(str(raw))
        key = valid.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(valid)
    return normalized


def _normalize_dataset_ids(dataset_ids: Sequence[str]) -> list[str]:
    if isinstance(dataset_ids, (str, bytes)) or not isinstance(dataset_ids, Sequence):
        raise TypeError("dataset_ids 必须为字符串序列")
    return [str(item) for item in dataset_ids]


def _safe_json_loads_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(x) for x in data]
    except (json.JSONDecodeError, TypeError):
        pass
    return []


def _widget_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "dashboard_id": str(row["dashboard_id"]),
        "title": str(row["title"]),
        "question": str(row["question"]),
        "sql_text": str(row["sql_text"]),
        "dataset_ids": _safe_json_loads_list(row["dataset_ids_json"]),
        "table_names": _safe_json_loads_list(row["table_names_json"]),
        "chart_hint": str(row["chart_hint"] or "table"),
        "position": int(row["position"] or 0),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def init_dashboard_tables(db_path: str) -> None:
    """幂等初始化看板与组件表结构。"""
    conn = _connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dashboards ("
            "id TEXT PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dashboard_widgets ("
            "id TEXT PRIMARY KEY, "
            "dashboard_id TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "question TEXT NOT NULL, "
            "sql_text TEXT NOT NULL, "
            "dataset_ids_json TEXT NOT NULL, "
            "table_names_json TEXT NOT NULL, "
            "chart_hint TEXT NOT NULL DEFAULT 'table', "
            "position INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dashboard_widgets_dashboard_pos "
            "ON dashboard_widgets (dashboard_id, position, created_at)"
        )
        conn.commit()
    finally:
        conn.close()


def list_dashboards(db_path: str) -> list[dict[str, Any]]:
    """列出所有看板及其组件数量。"""
    init_dashboard_tables(db_path)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT d.id, d.name, d.description, d.created_at, d.updated_at, "
            "COUNT(w.id) AS widget_count "
            "FROM dashboards d "
            "LEFT JOIN dashboard_widgets w ON w.dashboard_id = d.id "
            "GROUP BY d.id "
            "ORDER BY d.updated_at DESC, d.created_at DESC, d.id ASC"
        ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "description": str(r["description"]),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
                "widget_count": int(r["widget_count"] or 0),
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_dashboard(db_path: str, dashboard_id: str) -> dict[str, Any] | None:
    """获取单个看板详情及其有序组件列表。"""
    init_dashboard_tables(db_path)
    conn = _connect(db_path)
    try:
        dash_row = conn.execute(
            "SELECT id, name, description, created_at, updated_at "
            "FROM dashboards WHERE id = ?",
            (dashboard_id,),
        ).fetchone()
        if dash_row is None:
            return None
        widget_rows = conn.execute(
            "SELECT id, dashboard_id, title, question, sql_text, "
            "dataset_ids_json, table_names_json, chart_hint, position, "
            "created_at, updated_at "
            "FROM dashboard_widgets "
            "WHERE dashboard_id = ? "
            "ORDER BY position ASC, created_at ASC, id ASC",
            (dashboard_id,),
        ).fetchall()
        widgets = [_widget_row_to_dict(r) for r in widget_rows]
        return {
            "id": str(dash_row["id"]),
            "name": str(dash_row["name"]),
            "description": str(dash_row["description"]),
            "created_at": str(dash_row["created_at"]),
            "updated_at": str(dash_row["updated_at"]),
            "widget_count": len(widgets),
            "widgets": widgets,
        }
    finally:
        conn.close()


def create_dashboard(db_path: str, name: str, description: str = "") -> dict[str, Any]:
    """创建新看板。"""
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("看板名称不能为空")
    init_dashboard_tables(db_path)
    dashboard_id = _new_id("dash")
    now = _now_iso()
    clean_desc = (description or "").strip()
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO dashboards (id, name, description, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (dashboard_id, clean_name, clean_desc, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": dashboard_id,
        "name": clean_name,
        "description": clean_desc,
        "created_at": now,
        "updated_at": now,
        "widget_count": 0,
        "widgets": [],
    }


def delete_dashboard(db_path: str, dashboard_id: str) -> bool:
    """删除看板并级联删除其所有组件。"""
    init_dashboard_tables(db_path)
    conn = _connect(db_path)
    try:
        conn.execute(
            "DELETE FROM dashboard_widgets WHERE dashboard_id = ?",
            (dashboard_id,),
        )
        cursor = conn.execute(
            "DELETE FROM dashboards WHERE id = ?",
            (dashboard_id,),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def add_widget(
    db_path: str,
    dashboard_id: str,
    title: str,
    question: str,
    sql_text: str,
    dataset_ids: Sequence[str],
    table_names: Sequence[str],
    chart_hint: str = "table",
    position: int | None = None,
) -> dict[str, Any]:
    """向指定看板添加已通过只读校验的 SQL 组件。"""
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("组件标题不能为空")
    clean_sql = _validate_read_sql(sql_text)
    clean_dataset_ids = _normalize_dataset_ids(dataset_ids)
    clean_table_names = _normalize_table_names(table_names)
    clean_question = (question or "").strip()
    clean_chart_hint = (chart_hint or "table").strip() or "table"

    init_dashboard_tables(db_path)
    conn = _connect(db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM dashboards WHERE id = ?",
            (dashboard_id,),
        ).fetchone()
        if exists is None:
            raise ValueError(f"看板不存在: {dashboard_id}")

        if position is None:
            pos_row = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos "
                "FROM dashboard_widgets WHERE dashboard_id = ?",
                (dashboard_id,),
            ).fetchone()
            resolved_pos = int(pos_row["next_pos"]) if pos_row is not None else 0
        else:
            resolved_pos = int(position)

        widget_id = _new_id("wdg")
        now = _now_iso()
        conn.execute(
            "INSERT INTO dashboard_widgets ("
            "id, dashboard_id, title, question, sql_text, "
            "dataset_ids_json, table_names_json, chart_hint, position, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                widget_id,
                dashboard_id,
                clean_title,
                clean_question,
                clean_sql,
                json.dumps(clean_dataset_ids, ensure_ascii=False),
                json.dumps(clean_table_names, ensure_ascii=False),
                clean_chart_hint,
                resolved_pos,
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE dashboards SET updated_at = ? WHERE id = ?",
            (now, dashboard_id),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "id": widget_id,
        "dashboard_id": dashboard_id,
        "title": clean_title,
        "question": clean_question,
        "sql_text": clean_sql,
        "dataset_ids": clean_dataset_ids,
        "table_names": clean_table_names,
        "chart_hint": clean_chart_hint,
        "position": resolved_pos,
        "created_at": now,
        "updated_at": now,
    }


def delete_widget(db_path: str, dashboard_id: str, widget_id: str) -> bool:
    """删除看板中的指定组件。"""
    init_dashboard_tables(db_path)
    conn = _connect(db_path)
    try:
        cursor = conn.execute(
            "DELETE FROM dashboard_widgets WHERE id = ? AND dashboard_id = ?",
            (widget_id, dashboard_id),
        )
        deleted = cursor.rowcount > 0
        if deleted:
            conn.execute(
                "UPDATE dashboards SET updated_at = ? WHERE id = ?",
                (_now_iso(), dashboard_id),
            )
        conn.commit()
        return deleted
    finally:
        conn.close()


def refresh_widget(
    db_path: str,
    widget: Mapping[str, Any],
    max_rows: int = 100,
) -> dict[str, Any]:
    """零 LLM 调用地重新校验并执行单个看板组件。"""
    if max_rows < 1:
        raise ValueError(f"max_rows 必须为正整数，当前为: {max_rows}")

    widget_id = str(widget.get("id") or widget.get("widget_id") or "")
    title = str(widget.get("title") or "")
    sql_text = str(widget.get("sql_text") or "")
    fallback_hint = str(widget.get("chart_hint") or "table")
    raw_tables = widget.get("table_names") or []

    started = time.perf_counter()
    try:
        clean_sql = _validate_read_sql(sql_text)
        table_names = _normalize_table_names(raw_tables)
        with DataLoader(db_path) as loader:
            df = loader.execute_query(
                clean_sql,
                max_rows=max_rows + 1,
                allowed_tables=tuple(table_names),
            )
    except (
        ValueError,
        TypeError,
        PermissionError,
        TimeoutError,
        sqlite3.Error,
        OSError,
        RuntimeError,
    ) as exc:
        elapsed = round(time.perf_counter() - started, 4)
        return {
            "widget_id": widget_id,
            "title": title,
            "sql_text": sql_text,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "truncated": False,
            "chart_hint": fallback_hint,
            "execution_time": elapsed,
            "error": str(exc),
        }

    elapsed = round(time.perf_counter() - started, 4)
    truncated = len(df) > max_rows
    clipped = df.head(max_rows)
    columns = [str(col) for col in clipped.columns]
    rows = [
        {str(col): _to_json_scalar(val) for col, val in record.items()}
        for record in clipped.to_dict(orient="records")
    ]
    chart_hint = Visualizer.detect_chart_type(clipped)

    return {
        "widget_id": widget_id,
        "title": title,
        "sql_text": clean_sql,
        "columns": columns,
        "rows": rows,
        "row_count": len(clipped),
        "truncated": truncated,
        "chart_hint": chart_hint,
        "execution_time": elapsed,
        "error": None,
    }


def refresh_dashboard(
    db_path: str,
    dashboard_id: str,
    max_rows: int = 100,
) -> dict[str, Any] | None:
    """零 LLM 调用地刷新看板内所有有序组件。"""
    if max_rows < 1:
        raise ValueError(f"max_rows 必须为正整数，当前为: {max_rows}")
    dashboard = get_dashboard(db_path, dashboard_id)
    if dashboard is None:
        return None
    refreshed = [
        refresh_widget(db_path, widget, max_rows=max_rows)
        for widget in dashboard["widgets"]
    ]
    return {
        "dashboard_id": dashboard["id"],
        "name": dashboard["name"],
        "refreshed_at": _now_iso(),
        "widgets": refreshed,
    }
