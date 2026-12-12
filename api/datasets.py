"""Phase 2: 数据集注册表（上传入库、多数据集作用域）。

表名统一生成 `ds_<slug>_<shortid>`（纯 ASCII），杜绝注入；原始文件名只做展示。
"""

import io
import json
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from src.data_loader import DataLoader, optimize_dataframe_dtypes

from .errors import APIError, ErrorCode

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# P1-10：数据集数量上限（超出返回 429），限制单库表数量与磁盘膨胀
MAX_DATASETS = 50
# P1-11：xlsx 单个工作表声明维度估算的单元格数上限（解压炸弹防护）
MAX_XLSX_CELLS = 2_000_000
# P2-20：移除 .xls —— 解析所需的 xlrd 未在 requirements.txt/pyproject 中声明，放行必然 422
_ALLOWED_EXTS = (".csv", ".xlsx")
# OPT-04：数据集业务口径词典容量限制
MAX_GLOSSARY_TERMS = 30
MAX_GLOSSARY_TERM_LEN = 60
MAX_GLOSSARY_DEF_LEN = 200
MAX_GLOSSARY_SQL_LEN = 200


def init_dataset_tables(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS datasets "
            "(id TEXT PRIMARY KEY, name TEXT NOT NULL, table_name TEXT NOT NULL, "
            "rows INTEGER NOT NULL, created_at TEXT NOT NULL, profile_json TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dataset_glossary ("
            "id TEXT PRIMARY KEY, "
            "dataset_id TEXT NOT NULL, "
            "term TEXT NOT NULL, "
            "definition TEXT NOT NULL, "
            "sql_expr TEXT NOT NULL DEFAULT '', "
            "updated_at TEXT NOT NULL, "
            "UNIQUE(dataset_id, term)"
            ")"
        )
        # 幂等迁移：历史库若缺少 profile_json 列则补齐
        cols = {row[1] for row in conn.execute("PRAGMA table_info(datasets)").fetchall()}
        if "profile_json" not in cols:
            conn.execute("ALTER TABLE datasets ADD COLUMN profile_json TEXT")
        conn.commit()
    finally:
        conn.close()


def _slugify(filename: str) -> str:
    stem = os.path.splitext(os.path.basename(filename))[0]
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", stem).strip("_")[:24]
    return slug or "data"


def _read_csv_fallback(content: bytes) -> pd.DataFrame:
    """P2-21：CSV 编码回退链 utf-8-sig → gbk（中文 Excel 导出的 CSV 常见 GBK）。

    仅编码错误触发回退；其余解析异常原样抛给调用方转 422。
    """
    try:
        return pd.read_csv(io.BytesIO(content), encoding="utf-8-sig")
    except UnicodeDecodeError:
        return pd.read_csv(io.BytesIO(content), encoding="gbk")


def _check_xlsx_declared_cells(content: bytes) -> None:
    """P1-11：解析前用 openpyxl read_only 读取工作表声明的维度估算单元格数。

    xlsx 是 zip 容器，50MB 恶意工作簿可声明数亿单元格（解压炸弹），一次性
    pd.read_excel 会耗尽内存；超限直接拒绝，不给全量加载的机会。
    声明维度缺失（max_row/max_column 为 None）时无法估算，跳过该工作表，
    兜底仍有 50MB 上传大小限制。
    """
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True)
    except Exception as error:
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"文件解析失败：{error}") from error
    try:
        for worksheet in workbook.worksheets:
            rows, cols = worksheet.max_row, worksheet.max_column
            if rows is None or cols is None:
                continue
            if rows * cols > MAX_XLSX_CELLS:
                raise APIError(
                    ErrorCode.UPLOAD_REJECTED, 422,
                    f"工作表 {worksheet.title} 声明尺寸过大"
                    f"（约 {rows}×{cols} 单元格，上限 {MAX_XLSX_CELLS}），拒绝解析",
                )
    finally:
        workbook.close()


def register_upload(db_path: str, filename: str, content: bytes) -> dict:
    """校验并入库上传文件，返回数据集信息；非法输入抛 UPLOAD_REJECTED(422)（P2-19）。"""
    init_dataset_tables(db_path)
    if re.search(r"[\\/]|\.\.", filename):
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "非法文件名")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _ALLOWED_EXTS:
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"仅支持 CSV/Excel(.xlsx) 文件：{filename}")
    if len(content) > MAX_UPLOAD_BYTES:
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "文件超过 50MB 上限")

    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]
    finally:
        conn.close()
    if count >= MAX_DATASETS:
        raise APIError(
            ErrorCode.RATE_LIMITED, 429,
            f"数据集数量已达上限（{MAX_DATASETS} 个），请先清理旧数据集",
        )

    if ext == ".xlsx":
        _check_xlsx_declared_cells(content)  # P1-11：解析前先做声明维度上限检查
    try:
        if ext == ".csv":
            df = _read_csv_fallback(content)
        else:
            df = pd.read_excel(io.BytesIO(content))
    except Exception as error:
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"文件解析失败：{error}") from error

    table_name = f"ds_{_slugify(filename)}_{secrets.token_hex(3)}"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "无法生成合法表名")

    # 统一复用核心库类型推断（日期/数值转换 + 前导零编码保护）
    df = optimize_dataframe_dtypes(df)

    conn = sqlite3.connect(db_path)
    try:
        df.to_sql(table_name, conn, if_exists="replace", index=False)
    finally:
        conn.close()

    profile_json: str | None = None
    try:
        with DataLoader(db_path) as loader:
            profile = loader.profile_table(table_name)
        profile_json = json.dumps(profile, ensure_ascii=False)
    except Exception:
        logger.warning("生成数据集画像失败（不影响上传）: %s", table_name, exc_info=True)

    dataset_id = secrets.token_hex(4)
    created_at = datetime.now().isoformat(timespec="seconds")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO datasets (id, name, table_name, rows, created_at, profile_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (dataset_id, os.path.basename(filename), table_name, len(df), created_at, profile_json),
        )
        conn.commit()
    finally:
        conn.close()
    return {"id": dataset_id, "name": os.path.basename(filename),
            "table_name": table_name, "rows": len(df), "created_at": created_at}


def get_dataset_profile(db_path: str, table_name: str) -> dict[str, Any] | None:
    """读取已持久化的表画像缓存；库文件缺失或无缓存时安全返回 None。"""
    if not Path(db_path).is_file():
        return None
    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(datasets)").fetchall()}
        if "profile_json" not in cols:
            return None
        row = conn.execute(
            "SELECT profile_json FROM datasets WHERE table_name = ? ORDER BY created_at DESC LIMIT 1",
            (table_name,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    try:
        parsed = json.loads(row[0])
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def remove_dataset(db_path: str, dataset_id: str, table_name: str) -> None:
    """尽力撤销一次上传注册（P1-10：上传成功但配额记账失败的竞态回滚）。

    table_name 由 register_upload 服务端生成且通过白名单校验，非用户输入。
    """
    conn = sqlite3.connect(db_path)
    try:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
            conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        conn.execute("DELETE FROM datasets WHERE id = ?", (dataset_id,))
        try:
            conn.execute("DELETE FROM dataset_glossary WHERE dataset_id = ?", (dataset_id,))
        except sqlite3.OperationalError:
            pass
        conn.commit()
    except sqlite3.Error:
        logger.warning("撤销数据集注册失败: %s", dataset_id, exc_info=True)
    finally:
        conn.close()


def list_datasets(db_path: str) -> list:
    init_dataset_tables(db_path)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, name, table_name, rows, created_at FROM datasets ORDER BY created_at"
        ).fetchall()
        return [{"id": r[0], "name": r[1], "table_name": r[2], "rows": r[3], "created_at": r[4]} for r in rows]
    finally:
        conn.close()


def resolve_table(db_path: str, dataset_id) -> str:
    """dataset=None → 默认 orders 表；未知 id 抛 TABLE_NOT_FOUND(404)。"""
    if not dataset_id:
        return "orders"
    init_dataset_tables(db_path)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT table_name FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise APIError(ErrorCode.TABLE_NOT_FOUND, 404, f"数据集不存在：{dataset_id}")
    return row[0]


def _validate_glossary_dataset_id(db_path: str, dataset_id: str) -> str:
    """校验词典作用域 dataset_id：允许默认表 'orders' 或已注册数据集 ID。"""
    cleaned = (dataset_id or "").strip()
    if not cleaned:
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "dataset_id 不能为空")
    if cleaned == "orders":
        init_dataset_tables(db_path)
        return "orders"
    resolve_table(db_path, cleaned)
    return cleaned


def list_glossary(db_path: str, dataset_id: str) -> list[dict[str, Any]]:
    """读取指定数据集的业务口径词典列表。"""
    scope_id = _validate_glossary_dataset_id(db_path, dataset_id)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, dataset_id, term, definition, sql_expr, updated_at "
            "FROM dataset_glossary WHERE dataset_id = ? ORDER BY term",
            (scope_id,),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r[0],
            "dataset_id": r[1],
            "term": r[2],
            "definition": r[3],
            "sql_expr": r[4],
            "updated_at": r[5],
        }
        for r in rows
    ]


def replace_glossary(
    db_path: str, dataset_id: str, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """整套校验并原子替换指定数据集的业务口径词典（OPT-04）。"""
    scope_id = _validate_glossary_dataset_id(db_path, dataset_id)
    if len(items) > MAX_GLOSSARY_TERMS:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"单个数据集业务词典最多支持 {MAX_GLOSSARY_TERMS} 条术语",
        )

    normalized: list[tuple[str, str, str, str, str, str]] = []
    seen_terms: set[str] = set()
    now = datetime.now().isoformat(timespec="seconds")

    for idx, raw in enumerate(items, 1):
        term = str(raw.get("term") or "").strip()
        definition = str(raw.get("definition") or "").strip()
        sql_expr = str(raw.get("sql_expr") or "").strip()

        if not term:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"第 {idx} 条术语名称不能为空")
        if not definition:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"术语「{term}」业务定义不能为空")
        if len(term) > MAX_GLOSSARY_TERM_LEN:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term[:20]}...」超过 {MAX_GLOSSARY_TERM_LEN} 字符上限",
            )
        if len(definition) > MAX_GLOSSARY_DEF_LEN:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term}」定义超过 {MAX_GLOSSARY_DEF_LEN} 字符上限",
            )
        if len(sql_expr) > MAX_GLOSSARY_SQL_LEN:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term}」SQL 表达式超过 {MAX_GLOSSARY_SQL_LEN} 字符上限",
            )

        term_key = term.lower()
        if term_key in seen_terms:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"术语重复: {term}")
        seen_terms.add(term_key)
        normalized.append((secrets.token_hex(4), scope_id, term, definition, sql_expr, now))

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM dataset_glossary WHERE dataset_id = ?", (scope_id,))
        if normalized:
            conn.executemany(
                "INSERT INTO dataset_glossary "
                "(id, dataset_id, term, definition, sql_expr, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                normalized,
            )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        raise APIError(ErrorCode.QUERY_FAILED, 500, f"保存业务词典失败: {exc}") from exc
    finally:
        conn.close()

    return list_glossary(db_path, scope_id)


def format_glossary_text(items: list[dict[str, Any]]) -> str:
    """将业务词典条目格式化为注入 System Prompt 的紧凑文本。"""
    lines: list[str] = []
    for item in items:
        term = str(item.get("term") or "").strip()
        definition = str(item.get("definition") or "").strip()
        sql_expr = str(item.get("sql_expr") or "").strip()
        if not term:
            continue
        expr_part = f"；参考 SQL 口径: {sql_expr}" if sql_expr else ""
        lines.append(f"- {term}: {definition}{expr_part}")
    return "\n".join(lines)


def get_glossary_text_for_table(db_path: str, table_name: str) -> str:
    """按物理表名零建库安全读取对应数据集的词典文本；无词典或库缺失返回空串。"""
    if not Path(db_path).is_file():
        return ""
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "dataset_glossary" not in tables:
            return ""
        dataset_id: str | None = "orders" if table_name == "orders" else None
        if dataset_id is None and "datasets" in tables:
            row = conn.execute(
                "SELECT id FROM datasets WHERE table_name = ? ORDER BY created_at DESC LIMIT 1",
                (table_name,),
            ).fetchone()
            if row:
                dataset_id = row[0]
        if not dataset_id:
            return ""
        rows = conn.execute(
            "SELECT term, definition, sql_expr FROM dataset_glossary "
            "WHERE dataset_id = ? ORDER BY term",
            (dataset_id,),
        ).fetchall()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()

    items = [{"term": r[0], "definition": r[1], "sql_expr": r[2]} for r in rows]
    return format_glossary_text(items)
