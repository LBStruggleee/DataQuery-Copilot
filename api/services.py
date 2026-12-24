"""Service layer that adapts the existing Python modules for HTTP use."""

import os
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.data_cleaner import DataCleaner
from src.data_loader import DataLoader
from src.llm_client import LLMClient
from src.query_engine import QueryEngine
from src.relation_inferrer import infer_table_relations
from src.report_engine import (
    execute_report_plan,
    plan_report_subquestions_with_meta,
    save_report,
    synthesize_report,
)
from src.visualizer import Visualizer

from .datasets import (
    get_dataset_profile,
    get_examples_text_for_tables,
    get_glossary_text_for_table,
    get_glossary_text_for_tables,
    get_published_glossary_items_for_tables,
    get_relations_for_tables,
    increment_example_use_count,
    list_datasets,
    list_glossary,
    list_relations,
)
from .errors import APIError, ErrorCode

V1_MAX_ROWS = 100


class DataQueryService:
    def __init__(self, db_path: str, table_name: str = "orders"):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
            raise ValueError(f"无效的数据表名: {table_name}")
        self.db_path = db_path
        self.table_name = table_name

    def health(self) -> dict:
        database_ready = self._database_ready()
        api_key = os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")
        llm_configured = bool(api_key and api_key != "your_api_key_here")
        return {
            "status": "ok" if database_ready and llm_configured else "degraded",
            "database_ready": database_ready,
            "llm_configured": llm_configured,
        }

    def schema(self, table_name: str | None = None) -> dict:
        table = table_name or self.table_name
        with DataLoader(self.db_path) as loader:
            info = loader.get_table_info(table)
        if not info["columns"]:
            raise ValueError(f"数据表不存在: {table}")
        return info

    def quality(self, table_name: str | None = None) -> dict:
        table = table_name or self.table_name
        with DataLoader(self.db_path) as loader:
            # P2-25：质量统计基于前 10000 行采样，sampled_rows 显式标注实际扫描行数
            df = loader.execute_query(f'SELECT * FROM "{table}" LIMIT 10000')
        report = DataCleaner().quality_report(df)
        return {"table_name": table, "sampled_rows": int(len(df)), **report}

    def _database_ready(self) -> bool:
        if not Path(self.db_path).is_file():
            return False
        try:
            return bool(self.schema()["columns"])
        except Exception:
            return False

    @staticmethod
    def _resolve_dataset_id_for_table(db_path: str, table_name: str) -> str:
        """零建库安全地由物理表名反查数据集 ID（用于词典与样例匹配）。"""
        if table_name == "orders" or not Path(db_path).is_file():
            return "orders" if table_name == "orders" else table_name
        conn = sqlite3.connect(db_path)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "datasets" not in tables:
                return table_name
            row = conn.execute(
                "SELECT id FROM datasets WHERE table_name = ? ORDER BY created_at DESC LIMIT 1",
                (table_name,),
            ).fetchone()
            return str(row[0]) if row else table_name
        except sqlite3.Error:
            return table_name
        finally:
            conn.close()

    @staticmethod
    def _resolve_report_llm_timeout() -> float:
        raw = os.getenv("DQC_REPORT_LLM_TIMEOUT", "60.0")
        try:
            value = float(raw)
        except ValueError:
            return 60.0
        return value if value > 0 else 60.0

    @staticmethod
    def _build_optional_llm_client(timeout: float | None = None) -> LLMClient | None:
        """仅在已配置真实 API Key 时构造 LLMClient，否则返回 None 走确定性回退。"""
        api_key = os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY", "")
        if not api_key or api_key == "your_api_key_here":
            return None
        try:
            return LLMClient(timeout=timeout) if timeout is not None else LLMClient()
        except Exception:
            return None

    def query_page(
        self,
        question: str,
        clean_result: bool,
        max_retries: int,
        page: int,
        page_size: int,
        table_name: str | None = None,
        table_names: list[str] | None = None,
        dataset_ids: list[str] | None = None,
    ) -> dict:
        """v1 分页查询：失败抛 APIError，超限截断（兼容单表与多表联查）。"""
        examples_enabled = os.getenv("DQC_EXAMPLES_ENABLED", "1") != "0"
        matched_examples: list[dict[str, Any]] = []
        matched_glossary: list[dict[str, Any]] = []
        examples_text = ""

        if table_names is not None and len(table_names) > 1:
            pairs = (
                list(zip(dataset_ids, table_names))
                if dataset_ids and len(dataset_ids) == len(table_names)
                else [(tbl, tbl) for tbl in table_names]
            )
            scope_ds_ids = [p[0] for p in pairs]
            profiles_map: dict[str, dict[str, Any]] = {}
            for tbl in table_names:
                prof = get_dataset_profile(self.db_path, tbl)
                if prof is not None:
                    profiles_map[tbl] = prof
            glossary_text = get_glossary_text_for_tables(self.db_path, pairs) if dataset_ids else ""
            matched_glossary = (
                get_published_glossary_items_for_tables(self.db_path, pairs) if dataset_ids else []
            )
            relations = get_relations_for_tables(self.db_path, pairs) if dataset_ids else []
            if examples_enabled:
                examples_text, matched_examples = get_examples_text_for_tables(
                    self.db_path, question, scope_ds_ids
                )
            engine_kwargs: dict[str, Any] = {
                "db_path": self.db_path,
                "table_name": table_names[0],
                "table_names": table_names,
                "enable_cache": False,
                "enable_log": False,  # P2-34：API 路径不把用户问题/生成的 SQL 明文写入 logs/query_log.jsonl
                "table_profiles": profiles_map,
                "enable_examples": examples_enabled,
            }
            if relations:
                engine_kwargs["relations"] = relations
            if glossary_text:
                engine_kwargs["glossary_text"] = glossary_text
            if matched_glossary:
                engine_kwargs["matched_glossary"] = matched_glossary
            if examples_enabled and examples_text:
                engine_kwargs["examples_text"] = examples_text
                engine_kwargs["matched_examples"] = matched_examples
        else:
            table = (table_names[0] if table_names else None) or table_name or self.table_name
            single_ds_id = (
                dataset_ids[0]
                if dataset_ids
                else self._resolve_dataset_id_for_table(self.db_path, table)
            )
            cached_profile = get_dataset_profile(self.db_path, table)
            glossary_text = get_glossary_text_for_table(self.db_path, table)
            matched_glossary = get_published_glossary_items_for_tables(
                self.db_path, [(single_ds_id, table)]
            )
            if examples_enabled:
                examples_text, matched_examples = get_examples_text_for_tables(
                    self.db_path, question, [single_ds_id]
                )
            engine_kwargs = {
                "db_path": self.db_path,
                "table_name": table,
                "enable_cache": False,
                "enable_log": False,  # P2-34：API 路径不把用户问题/生成的 SQL 明文写入 logs/query_log.jsonl
                "table_profile": cached_profile,
                "enable_examples": examples_enabled,
            }
            if glossary_text:
                engine_kwargs["glossary_text"] = glossary_text
            if matched_glossary:
                engine_kwargs["matched_glossary"] = matched_glossary
            if examples_enabled and examples_text:
                engine_kwargs["examples_text"] = examples_text
                engine_kwargs["matched_examples"] = matched_examples

        with QueryEngine(**engine_kwargs) as engine:
            result = engine.ask(question, clean_result=clean_result, max_retries=max_retries)

        if result["error"]:
            # P2-26：优先按 engine result 的结构化 error_code 映射，字符串匹配仅作旧结果回退
            raise self._map_engine_error(result.get("error_code"), result["error"])

        if examples_enabled and matched_examples:
            matched_ids = [str(ex.get("id") or "") for ex in matched_examples if ex.get("id")]
            if matched_ids:
                increment_example_use_count(self.db_path, matched_ids)

        df = result["data"]
        total = len(df) if df is not None else 0
        truncated = total > V1_MAX_ROWS
        frame = df.iloc[:V1_MAX_ROWS] if df is not None else None
        rows = self._records(frame) if frame is not None else []
        visible_count = len(frame) if frame is not None else 0
        total_pages = max(1, -(-visible_count // page_size))
        safe_page = min(max(1, page), total_pages)
        page_rows = rows[(safe_page - 1) * page_size:safe_page * page_size]
        return {
            "question": result["question"],
            "sql": result["sql"],
            "columns": list(df.columns) if df is not None else [],
            "rows": page_rows,
            "row_count": visible_count,
            "page": safe_page,
            "page_size": page_size,
            "total_pages": total_pages,
            "truncated": truncated,
            "chart_hint": Visualizer.detect_chart_type(df) if df is not None else "table",
            "execution_time": result["execution_time"],
            "valid": result["valid"],
            "retries": result["retries"],
            "from_cache": result["from_cache"],
            "tables_used": result.get("tables_used") or [],
            "fanout_warning": result.get("fanout_warning"),
            "trace": result.get("trace"),
        }

    def _build_schema_text_for_pairs(self, pairs: list[tuple[str, str]]) -> str:
        """零异常安全构建报告规划所需的表结构摘要文本。"""
        if not pairs or not Path(self.db_path).is_file():
            return ""
        table_names = [tbl for _, tbl in pairs]
        try:
            with DataLoader(self.db_path) as loader:
                if len(table_names) == 1:
                    prof = get_dataset_profile(self.db_path, table_names[0])
                    return loader.get_schema_text(table_names[0], profile=prof)
                profiles_map: dict[str, dict[str, Any]] = {}
                for tbl in table_names:
                    prof = get_dataset_profile(self.db_path, tbl)
                    if prof is not None:
                        profiles_map[tbl] = prof
                relations = get_relations_for_tables(self.db_path, pairs)
                return loader.get_multi_table_schema_text(
                    table_names,
                    profiles=profiles_map or None,
                    relations=relations or None,
                )
        except Exception:
            return ""

    def plan_report_with_meta(
        self, question: str, pairs: list[tuple[str, str]]
    ) -> tuple[list[str], str, str | None]:
        """规划分析报告子问题并返回规划模式（llm/fallback）与回退原因。"""
        schema_text = self._build_schema_text_for_pairs(pairs)
        llm_client = self._build_optional_llm_client(timeout=self._resolve_report_llm_timeout())
        return plan_report_subquestions_with_meta(question, schema_text, llm_client=llm_client)

    def plan_report(self, question: str, pairs: list[tuple[str, str]]) -> list[str]:
        """规划分析报告子问题（优先 LLM，缺失密钥或失败自动回退确定性拆解）。"""
        steps, _, _ = self.plan_report_with_meta(question, pairs)
        return steps

    def generate_report(
        self,
        question: str,
        pairs: list[tuple[str, str]],
        title: str | None = None,
        sub_questions: list[str] | None = None,
    ) -> dict[str, Any]:
        """执行可追溯报告生成流程：规划 → 取证 → 综合 → 核验 → 持久化。"""
        dataset_ids = [ds_id for ds_id, _ in pairs]
        table_names = [tbl for _, tbl in pairs]
        cleaned_steps = [s.strip() for s in (sub_questions or []) if str(s).strip()]
        if not cleaned_steps:
            cleaned_steps = self.plan_report(question, pairs)

        examples_enabled = os.getenv("DQC_EXAMPLES_ENABLED", "1") != "0"
        glossary_text = (
            get_glossary_text_for_tables(self.db_path, pairs)
            if len(pairs) > 1
            else get_glossary_text_for_table(self.db_path, table_names[0])
        )
        matched_glossary = get_published_glossary_items_for_tables(self.db_path, pairs)
        relations = get_relations_for_tables(self.db_path, pairs) if len(pairs) > 1 else []
        profiles_map: dict[str, dict[str, Any]] = {}
        for tbl in table_names:
            prof = get_dataset_profile(self.db_path, tbl)
            if prof is not None:
                profiles_map[tbl] = prof

        def _engine_factory() -> QueryEngine:
            engine_kwargs: dict[str, Any] = {
                "db_path": self.db_path,
                "table_name": table_names[0],
                "enable_cache": False,
                "enable_log": False,
                "enable_examples": examples_enabled,
            }
            if len(table_names) > 1:
                engine_kwargs["table_names"] = table_names
                engine_kwargs["table_profiles"] = profiles_map
                if relations:
                    engine_kwargs["relations"] = relations
            elif table_names[0] in profiles_map:
                engine_kwargs["table_profile"] = profiles_map[table_names[0]]
            if glossary_text:
                engine_kwargs["glossary_text"] = glossary_text
            if matched_glossary:
                engine_kwargs["matched_glossary"] = matched_glossary
            return QueryEngine(**engine_kwargs)

        artifacts = execute_report_plan(cleaned_steps, _engine_factory, max_rows=V1_MAX_ROWS)
        llm_client = self._build_optional_llm_client(timeout=self._resolve_report_llm_timeout())
        document = synthesize_report(
            question=question,
            dataset_ids=dataset_ids,
            artifacts=artifacts,
            llm_client=llm_client,
            title=title,
        )
        save_report(self.db_path, document)
        return document.to_dict()

    def workspace_schema(self, dataset_table_pairs: list[tuple[str, str]]) -> dict[str, Any]:
        """汇总多表 Schema（含唯一性/空列标记）、表间关联关系与术语词典。"""
        if not dataset_table_pairs:
            return {"tables": [], "relations": [], "glossary": []}

        ds_meta_map = {item["id"]: item for item in list_datasets(self.db_path)}
        tables_out: list[dict[str, Any]] = []
        profiles_map: dict[str, dict[str, Any]] = {}
        glossary_out: list[dict[str, Any]] = []
        seen_glossary_ids: set[str] = set()

        with DataLoader(self.db_path) as loader:
            for ds_id, tbl_name in dataset_table_pairs:
                info = loader.get_table_info(tbl_name)
                if not info.get("columns"):
                    raise ValueError(f"数据表不存在: {tbl_name}")
                prof = get_dataset_profile(self.db_path, tbl_name)
                if prof is None:
                    try:
                        prof = loader.profile_table(tbl_name)
                    except Exception:
                        prof = {"row_count": 0, "columns": []}
                profiles_map[tbl_name] = prof

                prof_cols = {
                    str(c.get("name") or "").lower(): c
                    for c in (prof.get("columns") or [])
                    if c.get("name")
                }
                row_count = prof.get("row_count")
                if row_count is None:
                    cnt_df = loader.execute_query(
                        f'SELECT COUNT(*) AS cnt FROM "{tbl_name}"',
                        max_rows=1,
                        allowed_tables=(tbl_name,),
                    )
                    row_count = int(cnt_df.iloc[0]["cnt"]) if len(cnt_df) > 0 else 0

                disp_name = (
                    "电商订单样本（默认）"
                    if ds_id == "orders"
                    else str(ds_meta_map.get(ds_id, {}).get("name") or tbl_name)
                )
                tables_out.append({
                    "dataset_id": ds_id,
                    "name": disp_name,
                    "table_name": tbl_name,
                    "row_count": int(row_count),
                    "columns": [
                        {
                            "name": col["name"],
                            "type": col["type"],
                            "is_unique": bool(prof_cols.get(col["name"].lower(), {}).get("is_unique")),
                            "is_all_null": bool(prof_cols.get(col["name"].lower(), {}).get("is_all_null")),
                        }
                        for col in info["columns"]
                    ],
                })

                for g_item in list_glossary(self.db_path, ds_id):
                    if g_item["id"] not in seen_glossary_ids:
                        seen_glossary_ids.add(g_item["id"])
                        glossary_out.append(g_item)

            selected_ds_ids = [ds_id for ds_id, _ in dataset_table_pairs]
            relations_out = list_relations(self.db_path, selected_ds_ids) if len(selected_ds_ids) >= 2 else []
            if len(selected_ds_ids) >= 2 and not relations_out:
                tbl_to_ds = {tbl: ds_id for ds_id, tbl in dataset_table_pairs}
                inferred = infer_table_relations(
                    loader, [tbl for _, tbl in dataset_table_pairs], profiles=profiles_map
                )
                for idx, rel in enumerate(inferred, 1):
                    if rel.left_table in tbl_to_ds and rel.right_table in tbl_to_ds:
                        relations_out.append({
                            "id": f"inferred_{idx}",
                            "left_dataset_id": tbl_to_ds[rel.left_table],
                            "left_col": rel.left_col,
                            "right_dataset_id": tbl_to_ds[rel.right_table],
                            "right_col": rel.right_col,
                            "cardinality": rel.cardinality,
                            "source": rel.source,
                            "updated_at": "",
                        })

        return {"tables": tables_out, "relations": relations_out, "glossary": glossary_out}

    # P2-26：src 层 engine result.error_code → API 契约错误码的结构化映射表
    _ENGINE_ERROR_CODES: dict[str, tuple[ErrorCode, int]] = {
        "SQL_REJECTED": (ErrorCode.SQL_REJECTED, 422),
        "UNANSWERABLE_QUESTION": (ErrorCode.UNANSWERABLE_QUESTION, 422),
        "SQL_GENERATION_FAILED": (ErrorCode.SERVICE_UNAVAILABLE, 503),
        # P1-04 收尾：执行超时落地契约 §4.2 的 QUERY_TIMEOUT | 504（此前漂移为 500/QUERY_FAILED）
        "EXECUTION_TIMEOUT": (ErrorCode.QUERY_TIMEOUT, 504),
        "EXECUTION_FAILED": (ErrorCode.QUERY_FAILED, 500),
    }

    @classmethod
    def _map_engine_error(cls, error_code: str | None, error: str) -> APIError:
        """engine result.error → APIError。

        P2-26：优先按 src 层结构化 error_code 映射（src 改措辞不再静默漂移为 500）；
        engine result 未携带 error_code（旧版本）时回退到历史字符串匹配。
        EXECUTION_FAILED 中明确的 no such table 仍细化为 TABLE_NOT_FOUND(404)，与既有契约一致。
        """
        if error_code:
            code, status = cls._ENGINE_ERROR_CODES.get(error_code, (ErrorCode.QUERY_FAILED, 500))
            if code == ErrorCode.QUERY_FAILED and "no such table" in error:
                return APIError(ErrorCode.TABLE_NOT_FOUND, 404, error)
            return APIError(code, status, error)
        if "安全校验" in error:
            return APIError(ErrorCode.SQL_REJECTED, 422, error)
        if "no such table" in error:
            return APIError(ErrorCode.TABLE_NOT_FOUND, 404, error)
        if "SQL 生成失败" in error or "自动修正失败" in error:
            return APIError(ErrorCode.SERVICE_UNAVAILABLE, 503, error)
        return APIError(ErrorCode.QUERY_FAILED, 500, error)

    @classmethod
    def _records(cls, df: pd.DataFrame) -> list[dict[str, Any]]:
        return [
            {column: cls._json_value(value) for column, value in row.items()}
            for row in df.to_dict(orient="records")
        ]

    @staticmethod
    def _json_value(value: Any) -> Any:
        if value is None or pd.isna(value):
            return None
        if isinstance(value, (datetime, date, pd.Timestamp)):
            return value.isoformat()
        if isinstance(value, np.generic):
            return value.item()
        return value
