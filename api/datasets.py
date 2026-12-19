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
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from src.data_loader import DataLoader, optimize_dataframe_dtypes
from src.example_store import (
    format_examples_for_prompt,
    match_examples,
    validate_example_sql,
)
from src.relation_inferrer import infer_table_relations

from .errors import APIError, ErrorCode

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# P1-10：数据集数量上限（超出返回 429），限制单库表数量与磁盘膨胀
MAX_DATASETS = 50
# P1-11：xlsx 单个工作表声明维度估算的单元格数上限（解压炸弹防护）
MAX_XLSX_CELLS = 2_000_000
# P2-20：移除 .xls —— 解析所需的 xlrd 未在 requirements.txt/pyproject 中声明，放行必然 422
_ALLOWED_EXTS = (".csv", ".xlsx")
_BATCH_ALLOWED_EXTS = (".csv", ".xlsx", ".sqlite", ".db")
_SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
_EXCLUDED_SYSTEM_TABLES = frozenset(
    {
        "api_keys",
        "datasets",
        "dataset_glossary",
        "dataset_relations",
        "verified_examples",
        "dashboards",
        "dashboard_widgets",
        "reports",
    }
)
MAX_IMPORT_TABLES = 20
MAX_SQLITE_TABLE_ROWS = 200_000
MAX_RELATIONS = 50
MAX_MULTI_DATASETS = 10
VALID_CARDINALITIES = frozenset({"1:1", "1:N", "N:1", "M:N"})
VALID_RELATION_SOURCES = frozenset({"fk", "inferred", "manual"})
# OPT-04 / OPT-13：数据集业务口径词典容量与枚举限制
MAX_GLOSSARY_TERMS = 30
MAX_GLOSSARY_TERM_LEN = 60
MAX_GLOSSARY_DEF_LEN = 200
MAX_GLOSSARY_SQL_LEN = 200
MAX_GLOSSARY_SYNONYMS_LEN = 200
VALID_GLOSSARY_STATUSES = frozenset({"draft", "published"})
VALID_GLOSSARY_RULE_TYPES = frozenset({"metric", "filter_rule"})
# OPT-12：Verified Examples 状态枚举与限制
VALID_EXAMPLE_STATUSES = frozenset({"draft", "published"})
MAX_EXAMPLE_QUESTION_LEN = 300
MAX_EXAMPLE_SQL_LEN = 4000


def init_dataset_tables(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS datasets "
            "(id TEXT PRIMARY KEY, name TEXT NOT NULL, table_name TEXT NOT NULL, "
            "rows INTEGER NOT NULL, created_at TEXT NOT NULL, profile_json TEXT, group_id TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dataset_glossary ("
            "id TEXT PRIMARY KEY, "
            "dataset_id TEXT NOT NULL, "
            "term TEXT NOT NULL, "
            "definition TEXT NOT NULL, "
            "sql_expr TEXT NOT NULL DEFAULT '', "
            "updated_at TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'published', "
            "synonyms TEXT NOT NULL DEFAULT '', "
            "rule_type TEXT NOT NULL DEFAULT 'metric', "
            "UNIQUE(dataset_id, term)"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dataset_relations ("
            "id TEXT PRIMARY KEY, "
            "left_dataset_id TEXT NOT NULL, "
            "left_col TEXT NOT NULL, "
            "right_dataset_id TEXT NOT NULL, "
            "right_col TEXT NOT NULL, "
            "cardinality TEXT NOT NULL DEFAULT 'N:1', "
            "source TEXT NOT NULL DEFAULT 'manual', "
            "updated_at TEXT NOT NULL, "
            "UNIQUE(left_dataset_id, left_col, right_dataset_id, right_col)"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS verified_examples ("
            "id TEXT PRIMARY KEY, "
            "question TEXT NOT NULL, "
            "sql_text TEXT NOT NULL, "
            "dataset_ids_json TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'published', "
            "use_count INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL"
            ")"
        )
        # 幂等迁移：历史库若缺少 profile_json / group_id 列则补齐
        cols = {row[1] for row in conn.execute("PRAGMA table_info(datasets)").fetchall()}
        if "profile_json" not in cols:
            conn.execute("ALTER TABLE datasets ADD COLUMN profile_json TEXT")
        if "group_id" not in cols:
            conn.execute("ALTER TABLE datasets ADD COLUMN group_id TEXT")
        # 幂等迁移（OPT-13）：历史库若缺少 status / synonyms / rule_type 列则补齐
        g_cols = {row[1] for row in conn.execute("PRAGMA table_info(dataset_glossary)").fetchall()}
        if "status" not in g_cols:
            conn.execute(
                "ALTER TABLE dataset_glossary ADD COLUMN status TEXT NOT NULL DEFAULT 'published'"
            )
        if "synonyms" not in g_cols:
            conn.execute(
                "ALTER TABLE dataset_glossary ADD COLUMN synonyms TEXT NOT NULL DEFAULT ''"
            )
        if "rule_type" not in g_cols:
            conn.execute(
                "ALTER TABLE dataset_glossary ADD COLUMN rule_type TEXT NOT NULL DEFAULT 'metric'"
            )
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
    return _persist_dataframe_dataset(
        db_path,
        display_name=os.path.basename(filename),
        table_name=table_name,
        df=df,
        group_id=None,
        optimize_dtypes=True,
    )


def _persist_dataframe_dataset(
    db_path: str,
    display_name: str,
    table_name: str,
    df: pd.DataFrame,
    group_id: str | None = None,
    optimize_dtypes: bool = True,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "无法生成合法表名")

    if optimize_dtypes:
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
            "INSERT INTO datasets (id, name, table_name, rows, created_at, profile_json, group_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (dataset_id, display_name, table_name, len(df), created_at, profile_json, group_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "id": dataset_id,
        "name": display_name,
        "table_name": table_name,
        "rows": len(df),
        "created_at": created_at,
        "group_id": group_id,
    }


def _persist_relations_batch(db_path: str, rel_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rel_rows:
        return []
    now = datetime.now().isoformat(timespec="seconds")
    inserted_ids: list[str] = []
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for item in rel_rows:
            rel_id = secrets.token_hex(4)
            conn.execute(
                "INSERT OR IGNORE INTO dataset_relations "
                "(id, left_dataset_id, left_col, right_dataset_id, right_col, cardinality, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rel_id,
                    item["left_dataset_id"],
                    item["left_col"],
                    item["right_dataset_id"],
                    item["right_col"],
                    item.get("cardinality", "N:1"),
                    item.get("source", "inferred"),
                    now,
                ),
            )
            inserted_ids.append(rel_id)
        conn.commit()
    finally:
        conn.close()

    ds_ids = sorted(
        {item["left_dataset_id"] for item in rel_rows}
        | {item["right_dataset_id"] for item in rel_rows}
    )
    return list_relations(db_path, ds_ids)


def register_batch_import(db_path: str, filename: str, content: bytes) -> dict[str, Any]:
    """批量导入多表数据源：支持 .csv、多 Sheet .xlsx、以及安全隔离拷贝 .sqlite/.db。"""
    init_dataset_tables(db_path)
    if re.search(r"[\\/]|\.\.", filename):
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "非法文件名")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _BATCH_ALLOWED_EXTS:
        raise APIError(
            ErrorCode.UPLOAD_REJECTED,
            422,
            f"仅支持 CSV / Excel(.xlsx) / SQLite(.sqlite/.db) 文件：{filename}",
        )
    if len(content) > MAX_UPLOAD_BYTES:
        raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "文件超过 50MB 上限")

    conn = sqlite3.connect(db_path)
    try:
        existing_count = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]
    finally:
        conn.close()
    remaining = MAX_DATASETS - int(existing_count)
    if remaining <= 0:
        raise APIError(
            ErrorCode.RATE_LIMITED,
            429,
            f"数据集数量已达上限（{MAX_DATASETS} 个），请先清理旧数据集",
        )

    base_name = os.path.basename(filename)
    group_id = f"grp_{secrets.token_hex(4)}"
    created: list[dict[str, Any]] = []

    try:
        if ext == ".csv":
            try:
                df = _read_csv_fallback(content)
            except Exception as error:
                raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"文件解析失败：{error}") from error
            tbl = f"ds_{_slugify(base_name)}_{secrets.token_hex(3)}"
            created.append(
                _persist_dataframe_dataset(
                    db_path, base_name, tbl, df, group_id=group_id, optimize_dtypes=True
                )
            )
            return {"group_id": group_id, "datasets": created, "relations": []}

        if ext == ".xlsx":
            _check_xlsx_declared_cells(content)
            try:
                sheets = pd.read_excel(io.BytesIO(content), sheet_name=None)
            except Exception as error:
                raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"文件解析失败：{error}") from error

            non_empty = [
                (str(sheet_name), df)
                for sheet_name, df in sheets.items()
                if len(df.columns) > 0
            ]
            if not non_empty:
                raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "Excel 文件不包含任何有效工作表")
            if len(non_empty) > MAX_IMPORT_TABLES:
                raise APIError(
                    ErrorCode.UPLOAD_REJECTED,
                    422,
                    f"单次最多导入 {MAX_IMPORT_TABLES} 张表",
                )
            if len(non_empty) > remaining:
                raise APIError(
                    ErrorCode.RATE_LIMITED,
                    429,
                    f"数据集剩余容量不足（剩余 {remaining}，待导入 {len(non_empty)}）",
                )

            single_sheet = len(non_empty) == 1
            for sheet_name, df in non_empty:
                disp = base_name if single_sheet else f"{base_name}::{sheet_name}"
                slug = _slugify(f"{_slugify(base_name)}_{sheet_name}" if not single_sheet else base_name)
                tbl = f"ds_{slug}_{secrets.token_hex(3)}"
                created.append(
                    _persist_dataframe_dataset(
                        db_path, disp, tbl, df, group_id=group_id, optimize_dtypes=True
                    )
                )

            relations: list[dict[str, Any]] = []
            if len(created) >= 2:
                tbl_to_ds = {item["table_name"]: item["id"] for item in created}
                with DataLoader(db_path) as loader:
                    inferred = infer_table_relations(loader, [item["table_name"] for item in created])
                rel_rows = [
                    {
                        "left_dataset_id": tbl_to_ds[r.left_table],
                        "left_col": r.left_col,
                        "right_dataset_id": tbl_to_ds[r.right_table],
                        "right_col": r.right_col,
                        "cardinality": r.cardinality,
                        "source": r.source,
                    }
                    for r in inferred
                    if r.left_table in tbl_to_ds and r.right_table in tbl_to_ds
                ]
                relations = _persist_relations_batch(db_path, rel_rows)
            return {"group_id": group_id, "datasets": created, "relations": relations}

        # .sqlite / .db 安全隔离只读拷贝
        if len(content) < len(_SQLITE_MAGIC_HEADER) or content[:len(_SQLITE_MAGIC_HEADER)] != _SQLITE_MAGIC_HEADER:
            raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "非法的 SQLite 文件头")

        tmp_file = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp_path = tmp_file.name
        try:
            tmp_file.write(content)
            tmp_file.close()

            src_uri = f"file:{Path(tmp_path).resolve().as_posix()}?mode=ro"
            src_conn = sqlite3.connect(src_uri, uri=True)
            try:
                src_conn.execute("PRAGMA query_only = ON")
                src_rows = src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                src_tables = [
                    str(r[0])
                    for r in src_rows
                    if str(r[0]).lower() not in _EXCLUDED_SYSTEM_TABLES
                ]
                if not src_tables:
                    raise APIError(
                        ErrorCode.UPLOAD_REJECTED, 422, "SQLite 文件中未发现可导入的业务表"
                    )
                if len(src_tables) > MAX_IMPORT_TABLES:
                    raise APIError(
                        ErrorCode.UPLOAD_REJECTED,
                        422,
                        f"单次最多导入 {MAX_IMPORT_TABLES} 张表",
                    )
                if len(src_tables) > remaining:
                    raise APIError(
                        ErrorCode.RATE_LIMITED,
                        429,
                        f"数据集剩余容量不足（剩余 {remaining}，待导入 {len(src_tables)}）",
                    )

                src_to_ds: dict[str, dict[str, Any]] = {}
                fk_edges: list[tuple[str, str, str, str]] = []
                for src_tbl in src_tables:
                    escaped = src_tbl.replace('"', '""')
                    cnt = int(
                        src_conn.execute(f'SELECT COUNT(*) FROM "{escaped}"').fetchone()[0]
                    )
                    if cnt > MAX_SQLITE_TABLE_ROWS:
                        raise APIError(
                            ErrorCode.UPLOAD_REJECTED,
                            422,
                            f"表 {src_tbl} 行数超过单表 {MAX_SQLITE_TABLE_ROWS} 上限",
                        )
                    df = pd.read_sql_query(f'SELECT * FROM "{escaped}"', src_conn)
                    if len(df.columns) == 0:
                        continue
                    dst_tbl = f"ds_{_slugify(src_tbl)}_{secrets.token_hex(3)}"
                    info = _persist_dataframe_dataset(
                        db_path,
                        f"{base_name}::{src_tbl}",
                        dst_tbl,
                        df,
                        group_id=group_id,
                        optimize_dtypes=False,
                    )
                    created.append(info)
                    src_to_ds[src_tbl.lower()] = info

                    for fk in src_conn.execute(f'PRAGMA foreign_key_list("{escaped}")').fetchall():
                        to_tbl = str(fk[2] or "").strip()
                        from_col = str(fk[3] or "").strip()
                        to_col = str(fk[4] or "").strip() if fk[4] is not None else ""
                        if not to_tbl or not from_col:
                            continue
                        if not to_col:
                            to_esc = to_tbl.replace('"', '""')
                            pks = [
                                str(c[1])
                                for c in src_conn.execute(f'PRAGMA table_info("{to_esc}")').fetchall()
                                if int(c[5] or 0) > 0
                            ]
                            to_col = pks[0] if len(pks) == 1 else ""
                        if to_col:
                            fk_edges.append((src_tbl.lower(), from_col, to_tbl.lower(), to_col))
            except sqlite3.DatabaseError as error:
                raise APIError(ErrorCode.UPLOAD_REJECTED, 422, f"SQLite 读取失败：{error}") from error
            finally:
                src_conn.close()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

        if not created:
            raise APIError(ErrorCode.UPLOAD_REJECTED, 422, "SQLite 文件中未包含有效列的数据表")

        rel_rows_to_save: list[dict[str, Any]] = []
        seen_rel_keys: set[frozenset[tuple[str, str]]] = set()
        for src_l, fc, tgt_l, tc in fk_edges:
            if src_l not in src_to_ds or tgt_l not in src_to_ds or src_l == tgt_l:
                continue
            ds_left = src_to_ds[src_l]["id"]
            ds_right = src_to_ds[tgt_l]["id"]
            pk_key = frozenset({(ds_left, fc.lower()), (ds_right, tc.lower())})
            if pk_key in seen_rel_keys:
                continue
            seen_rel_keys.add(pk_key)
            rel_rows_to_save.append({
                "left_dataset_id": ds_left,
                "left_col": fc,
                "right_dataset_id": ds_right,
                "right_col": tc,
                "cardinality": "N:1",
                "source": "fk",
            })

        if len(created) >= 2:
            tbl_to_ds = {item["table_name"]: item["id"] for item in created}
            with DataLoader(db_path) as loader:
                inferred = infer_table_relations(loader, [item["table_name"] for item in created])
            for r in inferred:
                if r.left_table not in tbl_to_ds or r.right_table not in tbl_to_ds:
                    continue
                ds_left = tbl_to_ds[r.left_table]
                ds_right = tbl_to_ds[r.right_table]
                pk_key = frozenset({(ds_left, r.left_col.lower()), (ds_right, r.right_col.lower())})
                if pk_key in seen_rel_keys:
                    continue
                seen_rel_keys.add(pk_key)
                rel_rows_to_save.append({
                    "left_dataset_id": ds_left,
                    "left_col": r.left_col,
                    "right_dataset_id": ds_right,
                    "right_col": r.right_col,
                    "cardinality": r.cardinality,
                    "source": r.source,
                })

        relations = _persist_relations_batch(db_path, rel_rows_to_save)
        return {"group_id": group_id, "datasets": created, "relations": relations}
    except Exception:
        for item in created:
            remove_dataset(db_path, item["id"], item["table_name"])
        raise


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
        try:
            conn.execute(
                "DELETE FROM dataset_relations "
                "WHERE left_dataset_id = ? OR right_dataset_id = ?",
                (dataset_id, dataset_id),
            )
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
            "SELECT id, name, table_name, rows, created_at, group_id FROM datasets ORDER BY created_at"
        ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "table_name": r[2],
                "rows": r[3],
                "created_at": r[4],
                "group_id": r[5],
            }
            for r in rows
        ]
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


def resolve_tables(
    db_path: str,
    dataset_ids: Sequence[str] | None,
    single_dataset: str | None = None,
) -> list[tuple[str, str]]:
    """解析单表或多表列表为有序去重 `(dataset_id, table_name)` 对。"""
    if dataset_ids is None:
        if not single_dataset or single_dataset == "orders":
            return [("orders", "orders")]
        return [(single_dataset, resolve_table(db_path, single_dataset))]

    deduped: list[str] = []
    seen: set[str] = set()
    for raw_id in dataset_ids:
        ds_id = (raw_id or "").strip()
        if not ds_id:
            continue
        if ds_id not in seen:
            seen.add(ds_id)
            deduped.append(ds_id)

    if not deduped:
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "datasets 列表不能为空")
    if len(deduped) > MAX_MULTI_DATASETS:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"单次最多支持 {MAX_MULTI_DATASETS} 张表联合查询",
        )

    resolved: list[tuple[str, str]] = []
    for ds_id in deduped:
        if ds_id == "orders":
            init_dataset_tables(db_path)
            resolved.append(("orders", "orders"))
        else:
            resolved.append((ds_id, resolve_table(db_path, ds_id)))
    return resolved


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


def _normalize_glossary_synonyms(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
        return ", ".join(parts)
    return str(raw).strip()


def list_glossary(db_path: str, dataset_id: str) -> list[dict[str, Any]]:
    """读取指定数据集的业务口径词典列表（含 OPT-13 status/synonyms/rule_type）。"""
    scope_id = _validate_glossary_dataset_id(db_path, dataset_id)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, dataset_id, term, definition, sql_expr, updated_at, "
            "status, synonyms, rule_type "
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
            "status": r[6] or "published",
            "synonyms": r[7] or "",
            "rule_type": r[8] or "metric",
        }
        for r in rows
    ]


def replace_glossary(
    db_path: str, dataset_id: str, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """整套校验并原子替换指定数据集的业务口径词典（OPT-04 / OPT-13）。"""
    scope_id = _validate_glossary_dataset_id(db_path, dataset_id)
    if len(items) > MAX_GLOSSARY_TERMS:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"单个数据集业务词典最多支持 {MAX_GLOSSARY_TERMS} 条术语",
        )

    normalized: list[tuple[str, str, str, str, str, str, str, str, str]] = []
    seen_terms: set[str] = set()
    now = datetime.now().isoformat(timespec="seconds")

    for idx, raw in enumerate(items, 1):
        term = str(raw.get("term") or "").strip()
        definition = str(raw.get("definition") or "").strip()
        sql_expr = str(raw.get("sql_expr") or "").strip()
        status_raw = raw.get("status")
        status = "published" if status_raw is None or str(status_raw).strip() == "" else str(status_raw).strip().lower()
        synonyms = _normalize_glossary_synonyms(raw.get("synonyms"))
        rule_type_raw = raw.get("rule_type")
        rule_type = "metric" if rule_type_raw is None or str(rule_type_raw).strip() == "" else str(rule_type_raw).strip().lower()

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
        if status not in VALID_GLOSSARY_STATUSES:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term}」状态非法: {status}（仅支持 draft / published）",
            )
        if len(synonyms) > MAX_GLOSSARY_SYNONYMS_LEN:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term}」同义词超过 {MAX_GLOSSARY_SYNONYMS_LEN} 字符上限",
            )
        if rule_type not in VALID_GLOSSARY_RULE_TYPES:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"术语「{term}」规则类型非法: {rule_type}（仅支持 metric / filter_rule）",
            )

        term_key = term.lower()
        if term_key in seen_terms:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"术语重复: {term}")
        seen_terms.add(term_key)
        normalized.append(
            (secrets.token_hex(4), scope_id, term, definition, sql_expr, now, status, synonyms, rule_type)
        )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM dataset_glossary WHERE dataset_id = ?", (scope_id,))
        if normalized:
            conn.executemany(
                "INSERT INTO dataset_glossary "
                "(id, dataset_id, term, definition, sql_expr, updated_at, status, synonyms, rule_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
    """将已发布的业务词典条目格式化为注入 System Prompt 的紧凑文本（OPT-13）。"""
    lines: list[str] = []
    for item in items:
        status = str(item.get("status") or "published").strip().lower()
        if status != "published":
            continue
        term = str(item.get("term") or "").strip()
        definition = str(item.get("definition") or "").strip()
        sql_expr = str(item.get("sql_expr") or "").strip()
        synonyms = str(item.get("synonyms") or "").strip()
        rule_type = str(item.get("rule_type") or "metric").strip().lower()
        if not term:
            continue
        prefix = "[过滤规则] " if rule_type == "filter_rule" else ""
        syn_part = f"（同义词: {synonyms}）" if synonyms else ""
        expr_part = f"；参考 SQL 口径: {sql_expr}" if sql_expr else ""
        lines.append(f"- {prefix}{term}{syn_part}: {definition}{expr_part}")
    return "\n".join(lines)


def _fetch_published_glossary_rows(
    conn: sqlite3.Connection, dataset_id: str, g_cols: set[str]
) -> list[dict[str, Any]]:
    has_status = "status" in g_cols
    has_synonyms = "synonyms" in g_cols
    has_rule_type = "rule_type" in g_cols
    select_cols = [
        "id" if "id" in g_cols else "''",
        "dataset_id",
        "term",
        "definition",
        "sql_expr",
        "updated_at" if "updated_at" in g_cols else "''",
        "status" if has_status else "'published'",
        "synonyms" if has_synonyms else "''",
        "rule_type" if has_rule_type else "'metric'",
    ]
    where = "dataset_id = ?"
    params: tuple[Any, ...] = (dataset_id,)
    if has_status:
        where += " AND status = 'published'"
    rows = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM dataset_glossary WHERE {where} ORDER BY term",
        params,
    ).fetchall()
    return [
        {
            "id": r[0],
            "dataset_id": r[1],
            "term": r[2],
            "definition": r[3],
            "sql_expr": r[4],
            "updated_at": r[5],
            "status": r[6] or "published",
            "synonyms": r[7] or "",
            "rule_type": r[8] or "metric",
        }
        for r in rows
    ]


def get_glossary_text_for_table(db_path: str, table_name: str) -> str:
    """按物理表名零建库安全读取对应数据集的已发布词典文本；无词典或库缺失返回空串。"""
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
        g_cols = {row[1] for row in conn.execute("PRAGMA table_info(dataset_glossary)").fetchall()}
        items = _fetch_published_glossary_rows(conn, dataset_id, g_cols)
    except sqlite3.Error:
        return ""
    finally:
        conn.close()

    return format_glossary_text(items)


def get_published_glossary_items_for_tables(
    db_path: str, dataset_table_pairs: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """零建库安全读取选中数据集的已发布词典条目（按术语去重），供 Prompt 与 Trace 共用。"""
    if not Path(db_path).is_file() or not dataset_table_pairs:
        return []
    merged: list[dict[str, Any]] = []
    seen_terms: set[str] = set()
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "dataset_glossary" not in tables:
            return []
        g_cols = {row[1] for row in conn.execute("PRAGMA table_info(dataset_glossary)").fetchall()}
        for ds_id, tbl_name in dataset_table_pairs:
            scope_id = "orders" if (ds_id == "orders" or tbl_name == "orders") else ds_id
            items = _fetch_published_glossary_rows(conn, scope_id, g_cols)
            for item in items:
                t_key = str(item.get("term") or "").strip().lower()
                if t_key and t_key not in seen_terms:
                    seen_terms.add(t_key)
                    merged.append(item)
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return merged


def get_glossary_text_for_tables(
    db_path: str, dataset_table_pairs: Sequence[tuple[str, str]]
) -> str:
    """合并多个选中数据集的已发布业务口径词典（按术语去重）并格式化。"""
    merged = get_published_glossary_items_for_tables(db_path, dataset_table_pairs)
    return format_glossary_text(merged)


def list_relations(
    db_path: str, dataset_ids: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    """读取数据集关联关系列表，可选按选中数据集集合过滤。"""
    init_dataset_tables(db_path)
    scope = {d.strip() for d in (dataset_ids or ()) if d and d.strip()}
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, left_dataset_id, left_col, right_dataset_id, right_col, "
            "cardinality, source, updated_at FROM dataset_relations ORDER BY updated_at DESC, id"
        ).fetchall()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for r in rows:
        if scope and (r[1] not in scope or r[3] not in scope):
            continue
        items.append({
            "id": r[0],
            "left_dataset_id": r[1],
            "left_col": r[2],
            "right_dataset_id": r[3],
            "right_col": r[4],
            "cardinality": r[5],
            "source": r[6],
            "updated_at": r[7],
        })
    return items


def replace_relations(
    db_path: str,
    items: list[dict[str, Any]],
    scope_dataset_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """校验并原子替换数据集关联关系（可限定仅替换 scope_dataset_ids 内部边）。"""
    init_dataset_tables(db_path)
    if len(items) > MAX_RELATIONS:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"最多支持 {MAX_RELATIONS} 条表间关联关系",
        )

    scope_set = {d.strip() for d in (scope_dataset_ids or ()) if d and d.strip()}
    col_cache: dict[str, set[str]] = {}

    def _get_cols(ds_id: str) -> set[str]:
        if ds_id not in col_cache:
            tbl = "orders" if ds_id == "orders" else resolve_table(db_path, ds_id)
            with DataLoader(db_path) as loader:
                info = loader.get_table_info(tbl)
            cols = {c["name"].lower() for c in info.get("columns", [])}
            if not cols:
                raise APIError(ErrorCode.TABLE_NOT_FOUND, 404, f"数据集不存在：{ds_id}")
            col_cache[ds_id] = cols
        return col_cache[ds_id]

    for ds_id in scope_set:
        _get_cols(ds_id)

    now = datetime.now().isoformat(timespec="seconds")
    seen_edges: set[frozenset[tuple[str, str]]] = set()
    normalized: list[tuple[str, str, str, str, str, str, str, str]] = []

    for idx, raw in enumerate(items, 1):
        ld = str(raw.get("left_dataset_id") or "").strip()
        lc = str(raw.get("left_col") or "").strip()
        rd = str(raw.get("right_dataset_id") or "").strip()
        rc = str(raw.get("right_col") or "").strip()
        card = str(raw.get("cardinality") or "N:1").strip().upper()
        src = str(raw.get("source") or "manual").strip().lower()

        if not (ld and lc and rd and rc):
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"第 {idx} 条关联字段不能为空")
        if ld == rd:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"第 {idx} 条关联不支持同表自连接设置")
        if scope_set and (ld not in scope_set or rd not in scope_set):
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"第 {idx} 条关联包含当前作用域外的数据集",
            )
        if card not in VALID_CARDINALITIES:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"非法基数类型: {card}")
        if src not in VALID_RELATION_SOURCES:
            src = "manual"

        left_cols = _get_cols(ld)
        right_cols = _get_cols(rd)
        if lc.lower() not in left_cols:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"数据集 {ld} 不存在列 {lc}")
        if rc.lower() not in right_cols:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"数据集 {rd} 不存在列 {rc}")

        edge_key = frozenset({(ld, lc.lower()), (rd, rc.lower())})
        if edge_key in seen_edges:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, f"存在重复关联: {ld}.{lc} <-> {rd}.{rc}")
        seen_edges.add(edge_key)
        normalized.append((secrets.token_hex(4), ld, lc, rd, rc, card, src, now))

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if scope_set:
            placeholders = ", ".join("?" for _ in scope_set)
            params = tuple(scope_set) + tuple(scope_set)
            conn.execute(
                f"DELETE FROM dataset_relations "
                f"WHERE left_dataset_id IN ({placeholders}) AND right_dataset_id IN ({placeholders})",
                params,
            )
        else:
            conn.execute("DELETE FROM dataset_relations")
        if normalized:
            conn.executemany(
                "INSERT INTO dataset_relations "
                "(id, left_dataset_id, left_col, right_dataset_id, right_col, cardinality, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                normalized,
            )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        raise APIError(ErrorCode.QUERY_FAILED, 500, f"保存表间关联失败: {exc}") from exc
    finally:
        conn.close()

    return list_relations(db_path, list(scope_set) if scope_set else None)


def get_relations_for_tables(
    db_path: str, dataset_table_pairs: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """读取选中数据集之间的已保存关系，并映射为物理表名格式供 QueryEngine 使用。"""
    if len(dataset_table_pairs) < 2 or not Path(db_path).is_file():
        return []
    ds_to_tbl = {ds_id: tbl for ds_id, tbl in dataset_table_pairs}
    stored = list_relations(db_path, list(ds_to_tbl.keys()))
    result: list[dict[str, Any]] = []
    for rel in stored:
        lt = ds_to_tbl.get(rel["left_dataset_id"])
        rt = ds_to_tbl.get(rel["right_dataset_id"])
        if not lt or not rt:
            continue
        result.append({
            "left_table": lt,
            "left_col": rel["left_col"],
            "right_table": rt,
            "right_col": rel["right_col"],
            "cardinality": rel["cardinality"],
            "source": rel["source"],
            "confidence": 1.0 if rel["source"] in ("fk", "manual") else 0.9,
        })
    return result


def _normalize_example_dataset_ids(dataset_ids: Sequence[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in dataset_ids:
        ds_id = str(raw or "").strip()
        if ds_id and ds_id.lower() not in seen:
            seen.add(ds_id.lower())
            deduped.append(ds_id)
    if not deduped:
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "dataset_ids 不能为空")
    return deduped


def _row_to_example(row: tuple[Any, ...]) -> dict[str, Any]:
    try:
        parsed_ids = json.loads(row[3]) if row[3] else []
        if not isinstance(parsed_ids, list):
            parsed_ids = []
    except ValueError:
        parsed_ids = []
    return {
        "id": row[0],
        "question": row[1],
        "sql_text": row[2],
        "dataset_ids": [str(item) for item in parsed_ids],
        "status": row[4] or "published",
        "use_count": int(row[5] or 0),
        "updated_at": row[6],
    }


def list_examples(
    db_path: str,
    dataset_ids: Sequence[str] | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """读取 Verified Examples 列表，可选按 dataset_ids 交集与 status 过滤（OPT-12）。"""
    init_dataset_tables(db_path)
    status_filter: str | None = None
    if status is not None and str(status).strip():
        status_filter = str(status).strip().lower()
        if status_filter not in VALID_EXAMPLE_STATUSES:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"非法样例状态: {status}（仅支持 draft / published）",
            )
    scope = {str(d).strip().lower() for d in (dataset_ids or ()) if str(d).strip()}

    conn = sqlite3.connect(db_path)
    try:
        if status_filter:
            rows = conn.execute(
                "SELECT id, question, sql_text, dataset_ids_json, status, use_count, updated_at "
                "FROM verified_examples WHERE status = ? "
                "ORDER BY use_count DESC, updated_at DESC, id",
                (status_filter,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, question, sql_text, dataset_ids_json, status, use_count, updated_at "
                "FROM verified_examples ORDER BY use_count DESC, updated_at DESC, id"
            ).fetchall()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_example(row)
        if scope and not (scope & {d.lower() for d in item["dataset_ids"]}):
            continue
        items.append(item)
    return items


def create_example(
    db_path: str,
    question: str,
    sql_text: str,
    dataset_ids: Sequence[str],
    status: str = "published",
) -> dict[str, Any]:
    """创建 Verified Example；强校验 SQL 只读性，非法 SQL 抛 APIError(SQL_REJECTED, 422)。"""
    init_dataset_tables(db_path)
    cleaned_q = str(question or "").strip()
    if not cleaned_q:
        raise APIError(ErrorCode.INVALID_QUESTION, 422, "样例问题不能为空")
    if len(cleaned_q) > MAX_EXAMPLE_QUESTION_LEN:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"样例问题超过 {MAX_EXAMPLE_QUESTION_LEN} 字符上限",
        )
    if len(str(sql_text or "")) > MAX_EXAMPLE_SQL_LEN:
        raise APIError(
            ErrorCode.SQL_REJECTED,
            422,
            f"样例 SQL 超过 {MAX_EXAMPLE_SQL_LEN} 字符上限",
        )
    try:
        validated_sql = validate_example_sql(sql_text)
    except ValueError as exc:
        raise APIError(ErrorCode.SQL_REJECTED, 422, f"样例 SQL 未通过只读校验: {exc}") from exc

    norm_ds_ids = _normalize_example_dataset_ids(dataset_ids)
    norm_status = str(status or "published").strip().lower()
    if norm_status not in VALID_EXAMPLE_STATUSES:
        raise APIError(
            ErrorCode.INVALID_QUESTION,
            422,
            f"非法样例状态: {status}（仅支持 draft / published）",
        )

    example_id = secrets.token_hex(4)
    now = datetime.now().isoformat(timespec="seconds")
    ds_json = json.dumps(norm_ds_ids, ensure_ascii=False)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO verified_examples "
            "(id, question, sql_text, dataset_ids_json, status, use_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)",
            (example_id, cleaned_q, validated_sql, ds_json, norm_status, now),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "id": example_id,
        "question": cleaned_q,
        "sql_text": validated_sql,
        "dataset_ids": norm_ds_ids,
        "status": norm_status,
        "use_count": 0,
        "updated_at": now,
    }


def update_example(
    db_path: str,
    example_id: str,
    *,
    question: str | None = None,
    sql_text: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """更新指定 Verified Example；若更新 sql_text 则重新执行只读校验。"""
    init_dataset_tables(db_path)
    ex_id = str(example_id or "").strip()
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, question, sql_text, dataset_ids_json, status, use_count, updated_at "
            "FROM verified_examples WHERE id = ?",
            (ex_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise APIError(ErrorCode.TABLE_NOT_FOUND, 404, f"样例不存在：{ex_id}")

    current = _row_to_example(row)
    new_q = current["question"]
    if question is not None:
        new_q = str(question).strip()
        if not new_q:
            raise APIError(ErrorCode.INVALID_QUESTION, 422, "样例问题不能为空")
        if len(new_q) > MAX_EXAMPLE_QUESTION_LEN:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"样例问题超过 {MAX_EXAMPLE_QUESTION_LEN} 字符上限",
            )

    new_sql = current["sql_text"]
    if sql_text is not None:
        if len(str(sql_text)) > MAX_EXAMPLE_SQL_LEN:
            raise APIError(
                ErrorCode.SQL_REJECTED,
                422,
                f"样例 SQL 超过 {MAX_EXAMPLE_SQL_LEN} 字符上限",
            )
        try:
            new_sql = validate_example_sql(sql_text)
        except ValueError as exc:
            raise APIError(ErrorCode.SQL_REJECTED, 422, f"样例 SQL 未通过只读校验: {exc}") from exc

    new_ds_ids = current["dataset_ids"]
    if dataset_ids is not None:
        new_ds_ids = _normalize_example_dataset_ids(dataset_ids)

    new_status = current["status"]
    if status is not None:
        new_status = str(status).strip().lower()
        if new_status not in VALID_EXAMPLE_STATUSES:
            raise APIError(
                ErrorCode.INVALID_QUESTION,
                422,
                f"非法样例状态: {status}（仅支持 draft / published）",
            )

    now = datetime.now().isoformat(timespec="seconds")
    ds_json = json.dumps(new_ds_ids, ensure_ascii=False)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE verified_examples "
            "SET question = ?, sql_text = ?, dataset_ids_json = ?, status = ?, updated_at = ? "
            "WHERE id = ?",
            (new_q, new_sql, ds_json, new_status, now, ex_id),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "id": ex_id,
        "question": new_q,
        "sql_text": new_sql,
        "dataset_ids": new_ds_ids,
        "status": new_status,
        "use_count": current["use_count"],
        "updated_at": now,
    }


def delete_example(db_path: str, example_id: str) -> bool:
    """删除指定 Verified Example，返回是否确实删除。"""
    init_dataset_tables(db_path)
    ex_id = str(example_id or "").strip()
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("DELETE FROM verified_examples WHERE id = ?", (ex_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def increment_example_use_count(db_path: str, example_ids: Sequence[str]) -> int:
    """递增命中样例的使用次数（零建库安全）。"""
    clean_ids = [str(eid).strip() for eid in (example_ids or ()) if str(eid).strip()]
    if not clean_ids or not Path(db_path).is_file():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "verified_examples" not in tables:
            return 0
        placeholders = ", ".join("?" for _ in clean_ids)
        cur = conn.execute(
            f"UPDATE verified_examples SET use_count = use_count + 1 WHERE id IN ({placeholders})",
            tuple(clean_ids),
        )
        conn.commit()
        return cur.rowcount
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def get_examples_text_for_tables(
    db_path: str,
    question: str,
    dataset_ids: Sequence[str],
    top_k: int = 3,
) -> tuple[str, list[dict[str, Any]]]:
    """零建库安全检索与问题最匹配的已发布样例文本及元数据（OPT-12）。"""
    clean_ds_ids = [str(d).strip() for d in (dataset_ids or ()) if str(d).strip()]
    if not Path(db_path).is_file() or not question or not clean_ds_ids or top_k <= 0:
        return "", []
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "verified_examples" not in tables:
            return "", []
        rows = conn.execute(
            "SELECT id, question, sql_text, dataset_ids_json, status, use_count, updated_at "
            "FROM verified_examples WHERE status = 'published' "
            "ORDER BY use_count DESC, updated_at DESC, id"
        ).fetchall()
        table_names: list[str] = []
        ds_table_map: dict[str, str] = {}
        if "datasets" in tables:
            for d_id, t_name in conn.execute("SELECT id, table_name FROM datasets").fetchall():
                ds_table_map[str(d_id)] = str(t_name)
        for ds_id in clean_ds_ids:
            if ds_id == "orders":
                table_names.append("orders")
            elif ds_id in ds_table_map:
                table_names.append(ds_table_map[ds_id])
            else:
                table_names.append(ds_id)
    except sqlite3.Error:
        return "", []
    finally:
        conn.close()

    examples = [_row_to_example(r) for r in rows]
    matched = match_examples(
        question,
        examples,
        table_names=table_names,
        top_k=top_k,
        dataset_ids=clean_ds_ids,
    )
    if not matched:
        return "", []
    return format_examples_for_prompt(matched), matched
