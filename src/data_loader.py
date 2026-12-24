"""
数据接入层 - Data Loader

负责将 CSV/Excel 数据导入 SQLite，自动推断数据类型，
并提供表结构信息供 LLM 生成 SQL 时使用。
"""

import os
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional, Union

import pandas as pd

_SYSTEM_TABLES = frozenset(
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
_MAX_MULTI_SAMPLE_TABLES = 4
_MAX_MULTI_SAMPLE_COLS = 60
_LEADING_ZERO_CODE_RE = re.compile(r"0\d+")
_DATE_PARSE_RE = re.compile(
    r"^(?:"
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{4}-\d{2}"
    r"|\d{1,2}/\d{1,2}/\d{4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?"
    r")$"
)
_DATE_SAMPLE_RE = re.compile(
    r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?|\d{4}-\d{2})$"
)
_PROFILE_SAMPLE_MAX_VALUES = 8
_PROFILE_WIDE_TABLE_COL_THRESHOLD = 40
_PROFILE_WIDE_TABLE_MAX_VALUES = 4
_PROFILE_MAX_VALUE_CHARS = 40
_PROFILE_MAX_AVG_CHARS = 60


def _has_leading_zero_code(series: pd.Series) -> bool:
    """检查非空字符串是否包含前导零编号（如 '00123'），避免转为数值时丢失前导零。"""
    for val in series.dropna().tolist():
        text = str(val).strip()
        if _LEADING_ZERO_CODE_RE.fullmatch(text):
            return True
    return False


def _looks_like_date_series(non_null: pd.Series) -> bool:
    """预检样本是否全部符合常见日期/时间格式，避免对普通文本调用 pd.to_datetime 触发回退警告。"""
    samples = [str(v).strip() for v in non_null.iloc[:20].tolist()]
    return bool(samples) and all(_DATE_PARSE_RE.fullmatch(text) for text in samples)


def optimize_dataframe_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """自动推断并优化 DataFrame 列类型（供 CLI 与 Web 上传共用）。

    - 尝试将字符串列转为日期
    - 尝试将字符串列转为数值（保留带前导零的编号字符串）
    """
    for col in df.columns:
        is_str_col = df[col].dtype == "object" or isinstance(df[col].dtype, pd.StringDtype)
        if not is_str_col:
            continue

        non_null = df[col].dropna()
        if len(non_null) == 0:
            continue

        # 仅在样本匹配日期格式时尝试转日期，并显式指定 format 消除 pandas 2.x 回退警告
        if _looks_like_date_series(non_null):
            try:
                df[col] = pd.to_datetime(df[col], format="ISO8601", errors="raise")
                continue
            except (ValueError, TypeError):
                try:
                    df[col] = pd.to_datetime(df[col], format="mixed", errors="raise")
                    continue
                except (ValueError, TypeError):
                    pass

        # 保留带前导零编号，不强转数值
        if _has_leading_zero_code(non_null):
            continue

        # 尝试转数值
        try:
            df[col] = pd.to_numeric(df[col], errors="raise")
        except (ValueError, TypeError):
            pass

    return df


def _to_json_scalar(val: Any) -> Any:
    if val is None or pd.isna(val):
        return None
    if hasattr(val, "item"):
        return val.item()
    return val


def _clip_profile_str(text: str, limit: int = _PROFILE_MAX_VALUE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


class DataLoader:
    """数据接入层：文件 -> SQLite

    execute_query 自带资源边界：
    - 行数上限（max_rows，默认 10000）：fetchmany 分批物化，超出即截断；
    - 执行超时（query_timeout，默认 10s）：set_progress_handler 超时中断长查询；
    - 表白名单（allowed_tables，P1-09）：传入时用 set_authorizer 限制本次查询
      仅可 SELECT 白名单表（及 sqlite_master），LLM 生成 SQL 引用其他表/对象时
      返回明确错误。authorizer 只在查询窗口挂载，结束后移除，不影响 to_sql 写入。
    """

    # 表名白名单：与 API 层（api/services.py）的标识符正则保持一致
    _TABLE_NAME_PATTERN = r"[A-Za-z_][A-Za-z0-9_]*"

    # SQLite authorizer 行为码（Python 3.11+ 内置同名常量；此处带回退值保证兼容）
    _SQLITE_OK = getattr(sqlite3, "SQLITE_OK", 0)
    _SQLITE_DENY = getattr(sqlite3, "SQLITE_DENY", 1)
    _SQLITE_SELECT = getattr(sqlite3, "SQLITE_SELECT", 21)
    _SQLITE_READ = getattr(sqlite3, "SQLITE_READ", 20)
    _SQLITE_FUNCTION = getattr(sqlite3, "SQLITE_FUNCTION", 31)
    _SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)

    def __init__(
        self,
        db_path: str = "data/query.db",
        max_rows: int = 10000,
        query_timeout: float = 10.0,
    ):
        if max_rows < 1:
            raise ValueError(f"max_rows 必须为正整数，当前为: {max_rows}")
        if query_timeout <= 0:
            raise ValueError(f"query_timeout 必须为正数，当前为: {query_timeout}")
        self.db_path = db_path
        self.max_rows = max_rows
        self.query_timeout = query_timeout
        # 确保目录存在
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA journal_mode=WAL")  # 提升并发性能

    @classmethod
    def validate_table_name(cls, table_name: str) -> str:
        """校验表名为安全标识符（统一入口，防 f-string 拼接注入）

        CLI --table 与直接使用本库的调用方都经过这里，
        与 API 层已有的正则白名单保持同一规则。
        """
        if not isinstance(table_name, str) or not re.fullmatch(
            cls._TABLE_NAME_PATTERN, table_name
        ):
            raise ValueError(
                f"非法表名（仅允许字母/数字/下划线，且不以数字开头）: {table_name!r}"
            )
        return table_name

    def load_csv(self, filepath: str, table_name: str = "orders") -> dict:
        """
        从 CSV 文件导入数据到 SQLite

        Args:
            filepath: CSV 文件路径
            table_name: 目标表名

        Returns:
            包含表信息的字典（行数、列名、数据类型）
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"文件不存在: {filepath}")

        self.validate_table_name(table_name)

        # 读取 CSV
        df = pd.read_csv(filepath)

        # 自动推断并优化数据类型
        df = self._optimize_dtypes(df)

        # 写入 SQLite
        df.to_sql(table_name, self.conn, if_exists="replace", index=False)

        # 返回表信息
        table_info = self.get_table_info(table_name)
        table_info["row_count"] = len(df)
        return table_info

    def load_excel(
        self,
        filepath: str,
        table_name: str = "orders",
        sheet_name: Union[str, int] = 0,
    ) -> dict:
        """
        从 Excel 文件导入数据到 SQLite

        Args:
            filepath: Excel 文件路径
            table_name: 目标表名
            sheet_name: 工作表名或序号，默认导入第一个工作表

        Returns:
            包含表信息的字典
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"文件不存在: {filepath}")

        self.validate_table_name(table_name)

        # sheet_name 必须取单表（默认 0）；传 None 会让 pandas 返回 dict 导致崩溃
        df = pd.read_excel(filepath, sheet_name=sheet_name)
        if isinstance(df, dict):
            # 兜底：显式取第一个工作表
            df = next(iter(df.values()))

        df = self._optimize_dtypes(df)
        df.to_sql(table_name, self.conn, if_exists="replace", index=False)

        table_info = self.get_table_info(table_name)
        table_info["row_count"] = len(df)
        return table_info

    @classmethod
    def sanitize_table_identifier(cls, raw_name: str, prefix: str = "") -> str:
        """将任意 Sheet/源名清洗为安全的 ASCII SQLite 表标识符。"""
        base = re.sub(r"[^A-Za-z0-9_]+", "_", str(raw_name)).strip("_")
        if prefix:
            clean_prefix = re.sub(r"[^A-Za-z0-9_]+", "_", str(prefix)).strip("_")
            if clean_prefix:
                base = f"{clean_prefix}_{base}" if base else clean_prefix
        if not base:
            base = "sheet"
        if base[0].isdigit():
            base = f"sheet_{base}"
        return cls.validate_table_name(base)

    def load_excel_all_sheets(
        self,
        filepath: str,
        table_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """读取 Excel 所有非空工作表并批量写入 SQLite。"""
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"文件不存在: {filepath}")

        sheets = pd.read_excel(filepath, sheet_name=None)
        results: list[dict[str, Any]] = []
        used_names: set[str] = set()

        for sheet_name, df in sheets.items():
            if len(df.columns) == 0:
                continue
            base_tbl = self.sanitize_table_identifier(str(sheet_name), prefix=table_prefix)
            tbl = base_tbl
            suffix = 2
            while tbl.lower() in used_names:
                tbl = self.validate_table_name(f"{base_tbl}_{suffix}")
                suffix += 1
            used_names.add(tbl.lower())

            df = self._optimize_dtypes(df)
            df.to_sql(tbl, self.conn, if_exists="replace", index=False)
            info = self.get_table_info(tbl)
            info["row_count"] = len(df)
            info["sheet_name"] = str(sheet_name)
            results.append(info)

        if not results:
            raise ValueError(f"Excel 文件中未包含有效非空工作表: {filepath}")
        return results

    def list_user_tables(self) -> list[str]:
        """列出当前库中的所有业务数据表（过滤 sqlite_* 与平台管理表）。"""
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [str(r[0]) for r in rows if str(r[0]).lower() not in _SYSTEM_TABLES]

    def get_foreign_keys(self, table_name: str) -> list[dict[str, str]]:
        """读取指定表的显式外键定义。"""
        validated = self.validate_table_name(table_name)
        rows = self.conn.execute(f'PRAGMA foreign_key_list("{validated}")').fetchall()
        pk_cache: dict[str, Optional[str]] = {}
        fks: list[dict[str, str]] = []
        for row in rows:
            to_table = str(row[2] or "").strip()
            from_col = str(row[3] or "").strip()
            to_col = str(row[4] or "").strip() if row[4] is not None else ""
            if not to_table or not from_col:
                continue
            if not to_col:
                if to_table not in pk_cache:
                    pk_cache[to_table] = self._resolve_single_pk(to_table)
                to_col = pk_cache[to_table] or ""
            if not to_col:
                continue
            fks.append({
                "from_table": validated,
                "from_col": from_col,
                "to_table": to_table,
                "to_col": to_col,
            })
        return fks

    def _resolve_single_pk(self, table_name: str) -> Optional[str]:
        """当 SQLite FK 省略目标列名时，查询目标表的单列主键。"""
        try:
            validated = self.validate_table_name(table_name)
        except ValueError:
            return None
        cols = self.conn.execute(f'PRAGMA table_info("{validated}")').fetchall()
        pks = [str(c[1]) for c in cols if int(c[5] or 0) > 0]
        return pks[0] if len(pks) == 1 else None

    def _optimize_dtypes(self, df: pd.DataFrame) -> pd.DataFrame:
        """委托共用类型推断与优化函数，保持向后兼容。"""
        return optimize_dataframe_dtypes(df)

    def get_table_info(self, table_name: str = "orders") -> dict:
        """
        获取表结构信息，供 LLM 生成 SQL 时作为上下文

        Returns:
            {
                "table_name": "orders",
                "columns": [
                    {"name": "order_id", "type": "INTEGER"},
                    {"name": "amount", "type": "REAL"},
                    ...
                ]
            }
        """
        info = self.validate_table_name(table_name)
        cursor = self.conn.cursor()
        cursor.execute(f'PRAGMA table_info("{info}")')
        columns = cursor.fetchall()

        col_info = []
        for col in columns:
            col_info.append({
                "name": col[1],
                "type": col[2],
            })

        return {
            "table_name": table_name,
            "columns": col_info,
        }

    def profile_table(self, table_name: str = "orders", sample_rows: int = 1000) -> dict[str, Any]:
        """对指定表执行轻量采样画像（行数、低基数枚举、范围、日期格式、全空列、唯一性）。"""
        self.validate_table_name(table_name)
        if sample_rows < 1:
            raise ValueError(f"sample_rows 必须为正整数，当前为: {sample_rows}")

        info = self.get_table_info(table_name)
        if not info["columns"]:
            return {
                "table_name": table_name,
                "row_count": 0,
                "sampled_rows": 0,
                "columns": [],
            }

        cnt_df = self._execute_raw(
            f'SELECT COUNT(*) AS cnt FROM "{table_name}"',
            max_rows=1,
            allowed_tables=(table_name,),
        )
        row_count = int(cnt_df.iloc[0]["cnt"]) if len(cnt_df) > 0 else 0
        sample_df = self._execute_raw(
            f'SELECT * FROM "{table_name}" LIMIT {int(sample_rows)}',
            max_rows=sample_rows,
            allowed_tables=(table_name,),
        )
        sample_len = len(sample_df)

        col_profiles: list[dict[str, Any]] = []
        for col_meta in info["columns"]:
            col_name = col_meta["name"]
            col_type = col_meta["type"]
            series = (
                sample_df[col_name]
                if col_name in sample_df.columns
                else pd.Series([], dtype="object")
            )
            non_null = series.dropna()
            non_null_count = len(non_null)
            null_ratio = round(1.0 - (non_null_count / sample_len), 4) if sample_len > 0 else 0.0

            if row_count > 0 and non_null_count == 0:
                col_escaped = col_name.replace('"', '""')
                probe_df = self._execute_raw(
                    f'SELECT 1 FROM "{table_name}" WHERE "{col_escaped}" IS NOT NULL LIMIT 1',
                    max_rows=1,
                    allowed_tables=(table_name,),
                )
                is_all_null = len(probe_df) == 0
            else:
                is_all_null = False

            distinct_count = int(non_null.nunique()) if non_null_count > 0 else 0
            distinct_ratio = (
                round(distinct_count / non_null_count, 4) if non_null_count > 0 else 0.0
            )
            is_unique = bool(non_null_count >= 20 and distinct_ratio >= 0.95)

            is_num = pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series)
            min_value = _to_json_scalar(non_null.min()) if is_num and non_null_count > 0 else None
            max_value = _to_json_scalar(non_null.max()) if is_num and non_null_count > 0 else None

            date_sample: Optional[str] = None
            if non_null_count > 0 and not is_num:
                if pd.api.types.is_datetime64_any_dtype(series):
                    date_sample = _clip_profile_str(str(non_null.iloc[0]))
                else:
                    str_vals = [str(v).strip() for v in non_null.tolist()]
                    matched = [v for v in str_vals if _DATE_SAMPLE_RE.fullmatch(v)]
                    if len(matched) >= 0.8 * len(str_vals):
                        date_sample = _clip_profile_str(matched[0])

            sample_values: list[str] = []
            if (
                not is_num
                and not is_all_null
                and not is_unique
                and date_sample is None
                and 1 <= distinct_count <= 20
            ):
                str_series = non_null.astype(str)
                avg_len = float(str_series.str.len().mean()) if non_null_count > 0 else 0.0
                if avg_len <= _PROFILE_MAX_AVG_CHARS:
                    top_vals = str_series.value_counts().index.tolist()[:_PROFILE_SAMPLE_MAX_VALUES]
                    sample_values = [_clip_profile_str(str(v)) for v in top_vals]

            col_profiles.append({
                "name": col_name,
                "type": col_type,
                "null_ratio": null_ratio,
                "is_all_null": is_all_null,
                "distinct_count": distinct_count,
                "distinct_ratio": distinct_ratio,
                "is_unique": is_unique,
                "sample_values": sample_values,
                "min_value": min_value,
                "max_value": max_value,
                "date_sample": date_sample,
            })

        return {
            "table_name": table_name,
            "row_count": row_count,
            "sampled_rows": sample_len,
            "columns": col_profiles,
        }

    def get_schema_text(
        self,
        table_name: str = "orders",
        include_profile: Optional[bool] = None,
        profile: Optional[dict[str, Any]] = None,
        max_samples_override: Optional[int] = None,
    ) -> str:
        """获取表结构的文本描述，直接嵌入 prompt。

        开启 Profiling（默认，或受 DQC_SCHEMA_PROFILE_ENABLED 控制）时附带行数与列画像摘要。
        """
        use_profile = (
            os.getenv("DQC_SCHEMA_PROFILE_ENABLED", "1") != "0"
            if include_profile is None
            else bool(include_profile)
        )
        info = self.get_table_info(table_name)
        if not use_profile or not info["columns"]:
            lines = [f"表名: {info['table_name']}", "列:"]
            for col in info["columns"]:
                lines.append(f"  - {col['name']} ({col['type']})")
            return "\n".join(lines)

        prof = profile if profile is not None else self.profile_table(table_name)
        cols = prof.get("columns") or []
        max_samples = (
            _PROFILE_WIDE_TABLE_MAX_VALUES
            if len(cols) > _PROFILE_WIDE_TABLE_COL_THRESHOLD
            else _PROFILE_SAMPLE_MAX_VALUES
        )
        if max_samples_override is not None:
            max_samples = min(max_samples, max(0, int(max_samples_override)))
        lines = [f"表名: {info['table_name']} (总行数: {prof.get('row_count', 0)})", "列:"]
        for col in cols:
            tags: list[str] = []
            if col.get("is_all_null"):
                tags.append("[ALL_NULL]")
            else:
                if col.get("is_unique"):
                    tags.append("[unique]")
                if col.get("date_sample"):
                    tags.append(f'[date_sample: "{col["date_sample"]}"]')
                if col.get("min_value") is not None and col.get("max_value") is not None:
                    tags.append(f'[range: {col["min_value"]} .. {col["max_value"]}]')
                samples = (col.get("sample_values") or [])[:max_samples]
                if samples:
                    quoted = ", ".join(f'"{s}"' for s in samples)
                    tags.append(f"[values: {quoted}]")
            suffix = f" {' '.join(tags)}" if tags else ""
            lines.append(f"  - {col['name']} ({col['type']}){suffix}")
        return "\n".join(lines)

    def get_multi_table_schema_text(
        self,
        table_names: Sequence[str],
        profiles: Optional[Mapping[str, dict[str, Any]]] = None,
        relations: Optional[Sequence[Any]] = None,
        include_profile: Optional[bool] = None,
    ) -> str:
        """获取多张表的紧凑 Schema 描述与表间关联关系段。"""
        if not table_names:
            raise ValueError("table_names 不能为空")
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_tbl in table_names:
            tbl = self.validate_table_name(raw_tbl)
            key = tbl.lower()
            if key not in seen:
                seen.add(key)
                deduped.append(tbl)

        total_cols = sum(len(self.get_table_info(t).get("columns", [])) for t in deduped)
        sample_cap: Optional[int] = None
        if total_cols > _MAX_MULTI_SAMPLE_COLS:
            sample_cap = 2
        elif len(deduped) >= _MAX_MULTI_SAMPLE_TABLES:
            sample_cap = 4

        blocks = [
            self.get_schema_text(
                tbl,
                include_profile=include_profile,
                profile=profiles.get(tbl) if profiles else None,
                max_samples_override=sample_cap,
            )
            for tbl in deduped
        ]
        schema_str = "\n\n".join(blocks)

        if relations:
            rel_lines = ["表间关联关系 (RELATIONS):"]
            for rel in relations:
                if isinstance(rel, Mapping):
                    lt = rel.get("left_table", "")
                    lc = rel.get("left_col", "")
                    rt = rel.get("right_table", "")
                    rc = rel.get("right_col", "")
                    card = rel.get("cardinality", "N:1")
                    conf = float(rel.get("confidence", 1.0))
                else:
                    lt = getattr(rel, "left_table", "")
                    lc = getattr(rel, "left_col", "")
                    rt = getattr(rel, "right_table", "")
                    rc = getattr(rel, "right_col", "")
                    card = getattr(rel, "cardinality", "N:1")
                    conf = float(getattr(rel, "confidence", 1.0))
                if lt and lc and rt and rc:
                    rel_lines.append(f"  - {lt}.{lc} -> {rt}.{rc} [{card}, 置信度 {conf:.2f}]")
            if len(rel_lines) > 1:
                schema_str = f"{schema_str}\n\n" + "\n".join(rel_lines)

        return schema_str

    def execute_query(
        self,
        sql: str,
        max_rows: Optional[int] = None,
        allowed_tables: Optional[Sequence[str]] = None,
    ) -> pd.DataFrame:
        """
        执行 SQL 查询，返回 DataFrame

        资源边界（P1-05）：
        - 行数上限：用 cursor + fetchmany 只物化前 max_rows 行（额外多取 1 行用于
          判断是否截断），避免大笛卡尔积全量物化耗尽内存；
        - 超时中断：set_progress_handler 在虚拟机指令间隙检查 deadline，
          超时返回非零值使 SQLite 中断执行（如无终止的 WITH RECURSIVE）。

        表白名单（P1-09）：传入 allowed_tables 时挂载 sqlite3 set_authorizer，
        仅允许对白名单表（及 sqlite_master）做 SELECT 读取；引用其他表、
        写入、PRAGMA、ATTACH 等一律拒绝并抛出含被拒对象的明确错误。
        authorizer 只在本次查询窗口挂载，结束后移除，不影响 to_sql 写入路径。
        """
        limit = self.max_rows if max_rows is None else max_rows
        if limit < 1:
            raise ValueError(f"max_rows 必须为正整数，当前为: {limit}")
        return self._execute_raw(sql, max_rows=limit, allowed_tables=allowed_tables)

    def _execute_raw(
        self,
        sql: str,
        max_rows: int,
        allowed_tables: Optional[Sequence[str]] = None,
    ) -> pd.DataFrame:
        """底层受限只读查询执行器（供 execute_query 与内部画像/元数据探查共用）。"""
        limit = max_rows

        # P1-09：查询窗口表白名单（LLM 生成 SQL 的执行层防护）
        allowed: Optional[set] = None
        denied_objects: list = []
        if allowed_tables is not None:
            allowed = {str(t).lower() for t in allowed_tables}
            allowed.update({"sqlite_master", "sqlite_temp_master"})

            def _read_only_authorizer(action, arg1, arg2, db_name, source):
                # 语句级 SELECT / 标量函数 / 递归 CTE 放行；
                # 列级 READ 仅放行白名单表；其余动作（写入/DDL/PRAGMA/ATTACH/
                # 加载扩展等）拒绝并记录被拒对象，用于生成明确错误。
                if action in (self._SQLITE_SELECT, self._SQLITE_FUNCTION,
                              self._SQLITE_RECURSIVE):
                    return self._SQLITE_OK
                if action == self._SQLITE_READ:
                    if arg1 is None or str(arg1).lower() in allowed:
                        return self._SQLITE_OK
                    denied_objects.append(str(arg1))
                    return self._SQLITE_DENY
                denied_objects.append(str(arg1) if arg1 else "<statement>")
                return self._SQLITE_DENY

        deadline = time.monotonic() + self.query_timeout

        def _interrupt_on_timeout() -> int:
            # 返回非零值 -> SQLite 以 SQLITE_INTERRUPT 中断当前语句
            return 1 if time.monotonic() > deadline else 0

        self.conn.set_authorizer(_read_only_authorizer if allowed is not None else None)
        self.conn.set_progress_handler(_interrupt_on_timeout, 100_000)
        cursor = self.conn.cursor()
        try:
            cursor.execute(sql)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            rows = cursor.fetchmany(limit + 1) if columns else []
        except sqlite3.DatabaseError as e:
            if denied_objects:
                raise PermissionError(
                    f"SQL 被拒绝：引用了表白名单之外的数据库对象 {sorted(set(denied_objects))}，"
                    f"本次查询仅允许访问表 {sorted(allowed or ())}"
                ) from e
            if isinstance(e, sqlite3.OperationalError) and "interrupted" in str(e).lower():
                raise TimeoutError(
                    f"SQL 执行超过 {self.query_timeout}s，已被中断"
                ) from e
            raise
        finally:
            cursor.close()
            self.conn.set_authorizer(None)  # 查询窗口结束即移除，写入路径不受影响
            self.conn.set_progress_handler(None, 0)

        truncated = len(rows) > limit
        if truncated:
            rows = rows[:limit]

        return pd.DataFrame.from_records(rows, columns=columns)

    def close(self):
        """关闭数据库连接"""
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
