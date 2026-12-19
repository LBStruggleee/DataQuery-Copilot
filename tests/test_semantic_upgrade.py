"""OPT-13 语义层词典升级（草稿/发布、同义词、过滤规则标签、幂等迁移）测试。"""

import sqlite3

import pytest

from api.datasets import (
    format_glossary_text,
    get_glossary_text_for_table,
    get_glossary_text_for_tables,
    get_published_glossary_items_for_tables,
    init_dataset_tables,
    list_glossary,
    replace_glossary,
)
from api.errors import APIError


def test_glossary_idempotent_migration_on_legacy_table(tmp_path):
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    try:
        # 模拟 OPT-04 旧版 schema（无 status/synonyms/rule_type）
        conn.execute(
            "CREATE TABLE dataset_glossary ("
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
            "INSERT INTO dataset_glossary "
            "(id, dataset_id, term, definition, sql_expr, updated_at) "
            "VALUES ('g1', 'orders', 'GMV', '总成交额', 'SUM(amount)', '2026-01-01T00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    # 未迁移前只读查询也安全兼容
    legacy_text = get_glossary_text_for_table(db, "orders")
    assert "GMV: 总成交额" in legacy_text
    legacy_items = get_published_glossary_items_for_tables(db, [("orders", "orders")])
    assert len(legacy_items) == 1
    assert legacy_items[0]["status"] == "published"

    # 连续两次执行迁移，幂等且保留历史数据默认值
    init_dataset_tables(db)
    init_dataset_tables(db)

    items = list_glossary(db, "orders")
    assert len(items) == 1
    assert items[0]["status"] == "published"
    assert items[0]["synonyms"] == ""
    assert items[0]["rule_type"] == "metric"


def test_glossary_filters_drafts_and_formats_synonyms_and_filter_rule(tmp_path):
    db = str(tmp_path / "semantic.db")

    saved = replace_glossary(
        db,
        "orders",
        [
            {
                "term": "有效订单",
                "definition": "排除已取消和金额非正的订单",
                "sql_expr": "order_status != '已取消' AND amount > 0",
                "status": "published",
                "synonyms": "成交订单, 净订单",
                "rule_type": "filter_rule",
            },
            {
                "term": "毛GMV",
                "definition": "所有订单总额",
                "sql_expr": "SUM(amount)",
                # 缺省字段向后兼容
            },
            {
                "term": "未审核口径",
                "definition": "草稿定义不应注入 Prompt",
                "sql_expr": "SUM(secret_col)",
                "status": "draft",
                "synonyms": "内部草稿",
                "rule_type": "metric",
            },
        ],
    )
    assert len(saved) == 3

    # list_glossary 保留全部（包含 draft），供编辑管理
    all_items = list_glossary(db, "orders")
    assert {item["term"] for item in all_items} == {"有效订单", "毛GMV", "未审核口径"}

    # Prompt 文本注入与 Trace 列表均严禁包含 draft
    single_text = get_glossary_text_for_table(db, "orders")
    multi_text = get_glossary_text_for_tables(db, [("orders", "orders")])
    assert single_text == multi_text
    assert "[过滤规则] 有效订单（同义词: 成交订单, 净订单）" in single_text
    assert "- 毛GMV: 所有订单总额；参考 SQL 口径: SUM(amount)" in single_text
    assert "未审核口径" not in single_text
    assert "secret_col" not in single_text

    published_items = get_published_glossary_items_for_tables(db, [("orders", "orders")])
    assert {item["term"] for item in published_items} == {"有效订单", "毛GMV"}

    # 直接调用 format_glossary_text 也过滤 draft
    assert "未审核口径" not in format_glossary_text(all_items)


def test_glossary_rejects_invalid_status_and_rule_type(tmp_path):
    db = str(tmp_path / "invalid.db")

    with pytest.raises(APIError) as exc_status:
        replace_glossary(
            db,
            "orders",
            [{"term": "T1", "definition": "d", "status": "unknown"}],
        )
    assert exc_status.value.status == 422

    with pytest.raises(APIError) as exc_type:
        replace_glossary(
            db,
            "orders",
            [{"term": "T1", "definition": "d", "rule_type": "dimension"}],
        )
    assert exc_type.value.status == 422

    with pytest.raises(APIError) as exc_syn:
        replace_glossary(
            db,
            "orders",
            [{"term": "T1", "definition": "d", "synonyms": "x" * 201}],
        )
    assert exc_syn.value.status == 422
