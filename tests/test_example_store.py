"""OPT-12 Verified Examples 零向量匹配与 SQLite CRUD 单元测试。"""

import sqlite3

import pytest

from api.datasets import (
    _EXCLUDED_SYSTEM_TABLES,
    create_example,
    delete_example,
    get_examples_text_for_tables,
    increment_example_use_count,
    init_dataset_tables,
    list_examples,
    register_upload,
    update_example,
)
from api.errors import APIError, ErrorCode
from src.example_store import (
    format_examples_for_prompt,
    match_examples,
    validate_example_sql,
)


def test_excluded_system_tables_include_phase5_tables():
    for table in ("verified_examples", "dashboards", "dashboard_widgets", "reports"):
        assert table in _EXCLUDED_SYSTEM_TABLES


def test_validate_example_sql_enforces_readonly_single_statement():
    assert (
        validate_example_sql("  SELECT category, SUM(amount) FROM orders GROUP BY category  ")
        == "SELECT category, SUM(amount) FROM orders GROUP BY category"
    )
    assert validate_example_sql("WITH t AS (SELECT 1 AS a) SELECT a FROM t").startswith("WITH")

    for bad_sql in (
        "",
        "DELETE FROM orders",
        "DROP TABLE orders",
        "INSERT INTO orders VALUES (1)",
        "SELECT 1; DROP TABLE orders",
        "PRAGMA table_info(orders)",
        "SELECT load_extension('evil')",
    ):
        with pytest.raises(ValueError):
            validate_example_sql(bad_sql)


def test_match_examples_zero_vector_cjk_english_scope_and_status():
    examples = [
        {
            "id": "e1",
            "question": "各品类月度销售额是多少",
            "sql_text": "SELECT category, SUM(amount) FROM orders GROUP BY category",
            "dataset_ids": ["orders"],
            "status": "published",
            "use_count": 2,
        },
        {
            "id": "e2",
            "question": "各品类月度销售额草稿",
            "sql_text": "SELECT category, SUM(amount) FROM orders GROUP BY category",
            "dataset_ids": ["orders"],
            "status": "draft",
            "use_count": 99,
        },
        {
            "id": "e3",
            "question": "各品类月度销售额是多少",
            "sql_text": "SELECT category, SUM(rev) FROM other_tbl GROUP BY category",
            "dataset_ids": ["ds_other"],
            "status": "published",
            "use_count": 10,
        },
        {
            "id": "e4",
            "question": "Monthly revenue by region",
            "sql_text": "SELECT region, SUM(amount) FROM orders GROUP BY region",
            "dataset_ids": ["orders"],
            "status": "published",
            "use_count": 5,
        },
        {
            "id": "e5",
            "question": "最近十笔取消订单明细",
            "sql_text": "SELECT * FROM orders WHERE order_status = '已取消' LIMIT 10",
            "dataset_ids": ["orders"],
            "status": "published",
            "use_count": 1,
        },
        {
            "id": "e6",
            "question": "无关的英文天气预报",
            "sql_text": "SELECT 1",
            "dataset_ids": ["orders"],
            "status": "published",
            "use_count": 0,
        },
    ]

    # 中文 bigram 匹配：过滤 draft、隔离 dataset_ids、忽略零重叠
    matched_zh = match_examples("统计各品类销售额", examples, ["orders"], top_k=3)
    assert [m["id"] for m in matched_zh] == ["e1"]
    assert matched_zh[0]["score"] > 0

    # 英文 token 匹配
    matched_en = match_examples("revenue by region", examples, ["orders"], top_k=3)
    assert [m["id"] for m in matched_en] == ["e4"]

    # 作用域隔离到 ds_other
    matched_other = match_examples("各品类月度销售额", examples, ["ds_other"], top_k=3)
    assert [m["id"] for m in matched_other] == ["e3"]

    # 无重叠返回空
    assert match_examples("火星温度查询abc", examples, ["orders"], top_k=3) == []

    # 格式化输出
    text = format_examples_for_prompt(matched_zh)
    assert "各品类月度销售额是多少" in text
    assert "SELECT category, SUM(amount) FROM orders" in text
    assert format_examples_for_prompt([]) == ""


def test_examples_match_sql_table_when_dataset_ids_empty():
    examples = [
        {
            "id": "legacy",
            "question": "统计总订单数",
            "sql_text": "SELECT COUNT(*) FROM orders",
            "dataset_ids": [],
            "status": "published",
        }
    ]
    assert [m["id"] for m in match_examples("总订单数", examples, ["orders"])] == ["legacy"]
    assert match_examples("总订单数", examples, ["products"]) == []


def test_verified_examples_crud_and_zero_create_retrieval(tmp_path):
    missing_db = tmp_path / "missing_ex.db"
    assert get_examples_text_for_tables(str(missing_db), "销售额", ["orders"]) == ("", [])
    assert not missing_db.exists()
    assert increment_example_use_count(str(missing_db), ["x"]) == 0

    db = str(tmp_path / "examples.db")
    init_dataset_tables(db)
    sales_ds = register_upload(db, "sales.csv", b"region,amount\nBJ,100\nSH,200\n")

    # 拒绝危险 SQL
    with pytest.raises(APIError) as exc_bad:
        create_example(db, "删表", "DROP TABLE orders", ["orders"])
    assert exc_bad.value.code is ErrorCode.SQL_REJECTED
    assert exc_bad.value.status == 422

    # 拒绝空 dataset_ids / 非法状态
    with pytest.raises(APIError) as exc_ds:
        create_example(db, "测试", "SELECT 1", [])
    assert exc_ds.value.status == 422

    with pytest.raises(APIError) as exc_st:
        create_example(db, "测试", "SELECT 1", ["orders"], status="archived")
    assert exc_st.value.status == 422

    # 创建 published 与 draft
    e_pub = create_example(
        db,
        "按区域统计销售额总和",
        f'SELECT region, SUM(amount) FROM "{sales_ds["table_name"]}" GROUP BY region',
        [sales_ds["id"]],
        status="published",
    )
    e_draft = create_example(
        db,
        "按区域统计销售额草稿",
        f'SELECT region FROM "{sales_ds["table_name"]}"',
        [sales_ds["id"]],
        status="draft",
    )
    e_orders = create_example(
        db,
        "按品类统计订单销售额",
        "SELECT category, SUM(amount) FROM orders GROUP BY category",
        ["orders"],
        status="published",
    )

    assert len(list_examples(db)) == 3
    assert [x["id"] for x in list_examples(db, dataset_ids=["orders"])] == [e_orders["id"]]
    assert [x["id"] for x in list_examples(db, status="draft")] == [e_draft["id"]]

    # 检索只命中 published 且同作用域
    text, matched = get_examples_text_for_tables(db, "区域销售额", [sales_ds["id"]], top_k=3)
    assert [m["id"] for m in matched] == [e_pub["id"]]
    assert "SUM(amount)" in text
    assert "草稿" not in text

    # 递增 use_count
    assert increment_example_use_count(db, [e_pub["id"]]) == 1
    assert increment_example_use_count(db, [e_pub["id"]]) == 1
    refreshed = list_examples(db, dataset_ids=[sales_ds["id"]], status="published")
    assert refreshed[0]["use_count"] == 2

    # 更新样例（含非法 SQL 拦截）
    with pytest.raises(APIError) as exc_upd_bad:
        update_example(db, e_draft["id"], sql_text="DELETE FROM orders")
    assert exc_upd_bad.value.code is ErrorCode.SQL_REJECTED

    updated = update_example(db, e_draft["id"], status="published", question="查看区域列表")
    assert updated["status"] == "published"
    assert updated["question"] == "查看区域列表"
    assert updated["use_count"] == 0

    with pytest.raises(APIError) as exc_nf:
        update_example(db, "nope_id", question="x")
    assert exc_nf.value.status == 404

    # 删除
    assert delete_example(db, e_draft["id"]) is True
    assert delete_example(db, e_draft["id"]) is False
    assert len(list_examples(db)) == 2


def test_sqlite_batch_import_ignores_phase5_system_tables(tmp_path):
    """确认 verified_examples / dashboards / reports 等表不会被当作业务表暴露。"""
    from api.datasets import register_batch_import

    src_db = tmp_path / "src.sqlite"
    conn = sqlite3.connect(str(src_db))
    try:
        conn.execute("CREATE TABLE orders_biz (id INT, val INT)")
        conn.execute("INSERT INTO orders_biz VALUES (1, 100)")
        for sys_tbl in ("verified_examples", "dashboards", "dashboard_widgets", "reports"):
            conn.execute(f"CREATE TABLE {sys_tbl} (id TEXT)")
        conn.commit()
    finally:
        conn.close()

    dst_db = str(tmp_path / "dst.sqlite")
    res = register_batch_import(dst_db, "src.sqlite", src_db.read_bytes())
    assert [d["name"] for d in res["datasets"]] == ["src.sqlite::orders_biz"]
