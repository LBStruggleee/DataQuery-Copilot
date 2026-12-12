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
    {"api_keys", "datasets", "dataset_glossary", "dataset_relations"}
)
MAX_IMPORT_TABLES = 20
MAX_SQLITE_TABLE_ROWS = 200_000
MAX_RELATIONS = 50
MAX_MULTI_DATASETS = 10
VALID_CARDINALITIES = frozenset({"1:1", "1:N", "N:1", "M:N"})
VALID_RELATION_SOURCES = frozenset({"fk", "inferred", "manual"})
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
        # 幂等迁移：历史库若缺少 profile_json / group_id 列则补齐
        cols = {row[1] for row in conn.execute("PRAGMA table_info(datasets)").fetchall()}
        if "profile_json" not in cols:
            conn.execute("ALTER TABLE datasets ADD COLUMN profile_json TEXT")
        if "group_id" not in cols:
            conn.execute("ALTER TABLE datasets ADD COLUMN group_id TEXT")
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


def get_glossary_text_for_tables(
    db_path: str, dataset_table_pairs: Sequence[tuple[str, str]]
) -> str:
    """合并多个选中数据集的业务口径词典（按术语去重）并格式化。"""
    if not Path(db_path).is_file() or not dataset_table_pairs:
        return ""
    merged: list[dict[str, Any]] = []
    seen_terms: set[str] = set()
    for ds_id, tbl_name in dataset_table_pairs:
        if ds_id == "orders" or tbl_name == "orders":
            text_items = list_glossary(db_path, "orders") if Path(db_path).is_file() else []
        else:
            init_dataset_tables(db_path)
            text_items = list_glossary(db_path, ds_id)
        for item in text_items:
            t_key = str(item.get("term") or "").strip().lower()
            if t_key and t_key not in seen_terms:
                seen_terms.add(t_key)
                merged.append(item)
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
