"""Phase 3A 多表引擎单元测试（OPT-08 + OPT-09）。"""

import sqlite3

import pandas as pd
import sqlglot

from src.data_loader import DataLoader
from src.empty_probe import extract_filter_predicates, probe_filters_multi
from src.fanout_guard import check_join_fanout
from src.query_engine import QueryEngine
from src.relation_inferrer import TableRelation, infer_table_relations


def _build_ecommerce_db(db_path: str) -> None:
    """构造含显式 FK 的 users / orders / order_items 多表测试库。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE users ("
            "user_id INTEGER PRIMARY KEY, "
            "user_name TEXT NOT NULL, "
            "city TEXT NOT NULL, "
            "status TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE orders ("
            "order_id INTEGER PRIMARY KEY, "
            "user_id INTEGER NOT NULL, "
            "order_amount REAL NOT NULL, "
            "status TEXT NOT NULL, "
            "FOREIGN KEY(user_id) REFERENCES users(user_id))"
        )
        conn.execute(
            "CREATE TABLE order_items ("
            "item_id INTEGER PRIMARY KEY, "
            "order_id INTEGER NOT NULL, "
            "sku TEXT NOT NULL, "
            "subtotal REAL NOT NULL)"
        )
        # 构造足够多的行（>= 25 行）并包含管理表干扰项
        conn.execute("CREATE TABLE dataset_relations (id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO users VALUES (?, ?, ?, ?)",
            [(i, f"用户{i}", "北京" if i % 2 == 0 else "上海", "active") for i in range(101, 131)],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [(1000 + i, 101 + (i % 15), 100.0 + i, "active") for i in range(1, 31)],
        )
        conn.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?)",
            [(5000 + i, 1001 + (i % 15), f"SKU-{i % 5}", 25.0 + i) for i in range(1, 46)],
        )
        conn.commit()
    finally:
        conn.close()


def test_list_user_tables_and_foreign_keys(tmp_path):
    db = str(tmp_path / "mt.db")
    _build_ecommerce_db(db)

    with DataLoader(db) as loader:
        tables = loader.list_user_tables()
        assert tables == ["order_items", "orders", "users"]

        fks = loader.get_foreign_keys("orders")
        assert fks == [
            {
                "from_table": "orders",
                "from_col": "user_id",
                "to_table": "users",
                "to_col": "user_id",
            }
        ]
        assert loader.get_foreign_keys("order_items") == []


def test_load_excel_all_sheets_and_sanitization(tmp_path):
    xlsx = tmp_path / "multi.xlsx"
    with pd.ExcelWriter(xlsx, engine="openpyxl") as writer:
        pd.DataFrame({"id": [1, 2], "name": ["Alice", "Bob"]}).to_excel(
            writer, sheet_name="2026 Users!", index=False
        )
        pd.DataFrame({"order_id": [10, 11], "amount": [99.5, 50.0]}).to_excel(
            writer, sheet_name="订单表", index=False
        )
        pd.DataFrame().to_excel(writer, sheet_name="EmptySheet", index=False)

    db = str(tmp_path / "excel.db")
    with DataLoader(db) as loader:
        loaded = loader.load_excel_all_sheets(str(xlsx), table_prefix="wb")
        assert len(loaded) == 2
        names = [item["table_name"] for item in loaded]
        assert names[0] == "wb_2026_Users"
        assert names[1] == "wb"
        assert loaded[0]["row_count"] == 2
        assert loaded[1]["row_count"] == 2


def test_get_multi_table_schema_text_and_adaptive_trimming(tmp_path):
    db = str(tmp_path / "wide.db")
    conn = sqlite3.connect(db)
    try:
        for t_idx in range(4):
            cols = ", ".join(f"c_{i} TEXT" for i in range(18))
            conn.execute(f"CREATE TABLE t_{t_idx} ({cols})")
            for r in range(6):
                vals = ", ".join(f"'v_{i}_{r}'" for i in range(18))
                conn.execute(f"INSERT INTO t_{t_idx} VALUES ({vals})")
        conn.commit()
    finally:
        conn.close()

    rels = [
        TableRelation("t_0", "c_0", "t_1", "c_0", "N:1", "inferred", 0.95),
    ]
    with DataLoader(db) as loader:
        text = loader.get_multi_table_schema_text(
            ["t_0", "t_1", "t_2", "t_3"], relations=rels, include_profile=True
        )
        assert "表间关联关系 (RELATIONS):" in text
        assert "t_0.c_0 -> t_1.c_0 [N:1, 置信度 0.95]" in text
        # 4 表 × 18 列 = 72 列 (>60)，单列枚举样本被自适应裁剪为 <= 2 个
        first_c0_line = next(line for line in text.splitlines() if "- c_0 (" in line)
        samples_part = first_c0_line.split("[values: ")[1].split("]")[0]
        assert len(samples_part.split(", ")) <= 2


def test_infer_table_relations_fk_implicit_and_safeguards(tmp_path):
    db = str(tmp_path / "rel.db")
    conn = sqlite3.connect(db)
    try:
        # 显式 FK + 隐式 <entity>_id -> id (含上传前缀命名) + 同名 user_id
        conn.execute(
            "CREATE TABLE ds_users_a1b2c3 (id INTEGER PRIMARY KEY, name TEXT, status TEXT, tier INT)"
        )
        conn.execute(
            "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, user_id INTEGER, "
            "status TEXT, tier INT, level_code INT)"
        )
        conn.execute(
            "CREATE TABLE items (id INTEGER PRIMARY KEY, order_id INTEGER, qty INT, "
            "FOREIGN KEY(order_id) REFERENCES orders(order_id))"
        )
        conn.execute("CREATE TABLE other_system (id INTEGER PRIMARY KEY, level_code TEXT)")

        conn.executemany(
            "INSERT INTO ds_users_a1b2c3 VALUES (?, ?, ?, ?)",
            [(i, f"U{i}", "ok", (i % 5) + 1) for i in range(1, 26)],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
            [(100 + i, (i % 10) + 1, "ok", (i % 5) + 1, 999) for i in range(1, 31)],
        )
        conn.executemany(
            "INSERT INTO items VALUES (?, ?, ?)",
            [(1000 + i, 100 + (i % 15) + 1, 2) for i in range(1, 31)],
        )
        conn.executemany(
            "INSERT INTO other_system VALUES (?, ?)",
            [(i, "999") for i in range(1, 10)],
        )
        conn.commit()
    finally:
        conn.close()

    with DataLoader(db) as loader:
        rels = infer_table_relations(
            loader, ["ds_users_a1b2c3", "orders", "items", "other_system"]
        )

    pairs = {(r.left_table, r.left_col, r.right_table, r.right_col): r for r in rels}
    # 1. 显式 FK 命中
    assert ("items", "order_id", "orders", "order_id") in pairs
    assert pairs[("items", "order_id", "orders", "order_id")].source == "fk"
    assert pairs[("items", "order_id", "orders", "order_id")].cardinality == "N:1"
    assert pairs[("items", "order_id", "orders", "order_id")].confidence == 1.0

    # 2. 隐式 ds_users_<hex>.id <- orders.user_id 命中
    assert ("orders", "user_id", "ds_users_a1b2c3", "id") in pairs
    assert pairs[("orders", "user_id", "ds_users_a1b2c3", "id")].source == "inferred"

    # 3. 防护规则：屏蔽 status 同名、屏蔽密集小整数 tier(1..5)、屏蔽 INT vs TEXT 的 level_code、屏蔽 bare id==id
    joined_cols = {(r.left_col.lower(), r.right_col.lower()) for r in rels}
    assert ("status", "status") not in joined_cols
    assert ("tier", "tier") not in joined_cols
    assert ("level_code", "level_code") not in joined_cols
    assert ("id", "id") not in joined_cols


def test_fanout_guard_catches_and_exempts():
    rels = [
        TableRelation("orders", "user_id", "users", "user_id", "N:1", "fk", 1.0),
        TableRelation("order_items", "order_id", "orders", "order_id", "N:1", "fk", 1.0),
    ]
    profiles = {
        "users": {
            "columns": [
                {"name": "user_id", "is_unique": True, "distinct_count": 30, "distinct_ratio": 1.0, "null_ratio": 0.0},
                {"name": "budget", "is_unique": False, "distinct_count": 10, "distinct_ratio": 0.3, "null_ratio": 0.0},
            ]
        },
        "orders": {
            "columns": [
                {"name": "order_id", "is_unique": True, "distinct_count": 30, "distinct_ratio": 1.0, "null_ratio": 0.0},
                {"name": "user_id", "is_unique": False, "distinct_count": 15, "distinct_ratio": 0.5, "null_ratio": 0.0},
                {"name": "order_amount", "is_unique": False, "distinct_count": 25, "distinct_ratio": 0.8, "null_ratio": 0.0},
            ]
        },
        "order_items": {
            "columns": [
                {"name": "item_id", "is_unique": True, "distinct_count": 45, "distinct_ratio": 1.0, "null_ratio": 0.0},
                {"name": "order_id", "is_unique": False, "distinct_count": 15, "distinct_ratio": 0.33, "null_ratio": 0.0},
                {"name": "subtotal", "is_unique": False, "distinct_count": 30, "distinct_ratio": 0.66, "null_ratio": 0.0},
            ]
        },
    }

    # 1. 1:N JOIN 上直接 SUM("一"侧度量) -> 必须拦截
    bad_sql = (
        "SELECT SUM(o.order_amount) FROM orders o "
        "JOIN order_items i ON o.order_id = i.order_id"
    )
    warnings = check_join_fanout(sqlglot.parse_one(bad_sql, read="sqlite"), rels, profiles)
    assert len(warnings) == 1
    assert "orders.order_amount" in warnings[0]

    # 2. 对"多"侧明细列求和、N:1 查找表、COUNT(*)、COUNT(DISTINCT ...)、窗口聚合 -> 均放行
    safe_queries = [
        "SELECT u.city, SUM(o.order_amount) FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city",
        "SELECT o.order_id, SUM(i.subtotal) FROM orders o JOIN order_items i ON o.order_id = i.order_id GROUP BY o.order_id",
        "SELECT COUNT(*), COUNT(DISTINCT o.order_id) FROM orders o JOIN order_items i ON o.order_id = i.order_id",
        (
            "WITH item_agg AS (SELECT order_id, SUM(subtotal) AS s FROM order_items GROUP BY order_id) "
            "SELECT SUM(o.order_amount), SUM(ia.s) FROM orders o JOIN item_agg ia ON o.order_id = ia.order_id"
        ),
        (
            "SELECT o.order_id, SUM(o.order_amount) OVER (PARTITION BY o.user_id) "
            "FROM orders o JOIN order_items i ON o.order_id = i.order_id"
        ),
    ]
    for q in safe_queries:
        assert check_join_fanout(sqlglot.parse_one(q, read="sqlite"), rels, profiles) == [], q


def test_probe_filters_multi_routing(tmp_path):
    db = str(tmp_path / "probe_mt.db")
    _build_ecommerce_db(db)

    sql = (
        "SELECT u.user_name, o.order_amount FROM orders o "
        "JOIN users u ON o.user_id = u.user_id "
        "WHERE u.city = 'Shenzhen' AND status = 'paused' AND o.order_amount > 99999"
    )
    stmt = sqlglot.parse_one(sql, read="sqlite")
    preds = extract_filter_predicates(stmt)
    table_cols = {
        "users": ["user_id", "user_name", "city", "status"],
        "orders": ["order_id", "user_id", "order_amount", "status"],
    }

    with DataLoader(db) as loader:
        findings = probe_filters_multi(loader, table_cols, stmt, preds)

    # city (u.city -> users) 与 order_amount (o.order_amount -> orders) 被精准探测；
    # status 同名未限定被安全跳过，不崩溃不误探
    cols = {f.column: f for f in findings}
    assert "city" in cols and cols["city"].matched_zero is True
    assert "北京" in cols["city"].hint or "上海" in cols["city"].hint
    assert "order_amount" in cols and cols["order_amount"].matched_zero is True
    assert "status" not in cols


def test_query_engine_multi_table_join_fanout_and_probe(tmp_path, monkeypatch):
    db = str(tmp_path / "qe_mt.db")
    _build_ecommerce_db(db)

    class ScriptedMultiLLM:
        def __init__(self):
            self.schemas: list[str] = []
            self.fix_reasons: list[str] = []
            self._gen_queue: list[str] = []
            self._fix_queue: list[str] = []

        def generate_sql(self, question, schema_text, glossary_text=None):
            self.schemas.append(schema_text)
            return self._gen_queue.pop(0)

        def fix_sql(self, question, schema_text, bad_sql, error, history=None, glossary_text=None):
            self.fix_reasons.append(error)
            return self._fix_queue.pop(0)

        def validate_sql(self, sql):
            return True

    eng = QueryEngine(
        db_path=db,
        table_names=["orders", "users", "order_items"],
        enable_cache=True,
        enable_log=False,
    )
    fake = ScriptedMultiLLM()
    monkeypatch.setattr(eng, "llm", fake)

    try:
        # 1. 多表 JOIN 查询命中 + tables_used 填充
        fake._gen_queue.append(
            "SELECT u.city, SUM(o.order_amount) AS total_amt "
            "FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city ORDER BY u.city"
        )
        res1 = eng.ask("按城市统计订单金额", max_retries=2)
        assert res1["error"] is None
        assert res1["valid"] is True
        assert res1["row_count"] == 2
        assert res1["tables_used"] == ["orders", "users"]
        assert "表间关联关系 (RELATIONS):" in fake.schemas[-1]

        # 2. 扇出风险触发一次 fix_sql 改写为 CTE 预聚合（无告警返回）
        fake._gen_queue.append(
            "SELECT SUM(o.order_amount) AS bad_total "
            "FROM orders o JOIN order_items i ON o.order_id = i.order_id"
        )
        fake._fix_queue.append(
            "WITH item_agg AS (SELECT order_id, SUM(subtotal) AS s FROM order_items GROUP BY order_id) "
            "SELECT SUM(o.order_amount) AS total_amt FROM orders o JOIN item_agg ia ON o.order_id = ia.order_id"
        )
        res2 = eng.ask("统计有明细订单的总金额", max_retries=2)
        assert res2["error"] is None
        assert res2["retries"] == 1
        assert res2["fanout_warning"] is None
        assert "扇出" in fake.fix_reasons[-1]

        # 3. 扇出二次仍输出同等 SQL 时非阻断放行并写入 fanout_warning
        same_fanout_sql = (
            "SELECT SUM(o.order_amount) AS same_total "
            "FROM orders o JOIN order_items i ON o.order_id = i.order_id"
        )
        fake._gen_queue.append(same_fanout_sql)
        fake._fix_queue.append(same_fanout_sql)
        res3 = eng.ask("再次统计有明细订单总金额", max_retries=2)
        assert res3["error"] is None
        assert res3["valid"] is True
        assert res3["fanout_warning"] is not None
        assert "orders.order_amount" in res3["fanout_warning"]

        # 4. 多表空结果探针按别名 u.city 探测并自动修正
        fake._gen_queue.append(
            "SELECT u.user_name, o.order_amount FROM orders o JOIN users u ON o.user_id = u.user_id "
            "WHERE u.city = 'Beijing'"
        )
        fake._fix_queue.append(
            "SELECT u.user_name, o.order_amount FROM orders o JOIN users u ON o.user_id = u.user_id "
            "WHERE u.city = '北京'"
        )
        res4 = eng.ask("北京用户的订单", max_retries=2)
        assert res4["error"] is None
        assert res4["probed"] is True
        assert res4["row_count"] > 0

        # 5. 表白名单拦截未授权系统表
        fake._gen_queue.append("SELECT * FROM dataset_relations")
        res5 = eng.ask("查看系统关系表", max_retries=0)
        assert res5["error_code"] == "EXECUTION_FAILED"
        assert "白名单" in res5["error"]
    finally:
        eng.close()


def test_reserved_keyword_table_name_quoted(tmp_path):
    """回归：BIRD financial 库含 SQLite 保留字表名 `order`，PRAGMA 与采样查询需引号转义。"""
    db = str(tmp_path / "reserved.db")
    conn = sqlite3.connect(db)
    try:
        conn.execute('CREATE TABLE "order" (order_id INTEGER PRIMARY KEY, amount REAL)')
        conn.executemany('INSERT INTO "order" VALUES (?, ?)', [(1, 12.5), (2, 25.0)])
        conn.commit()
    finally:
        conn.close()

    with DataLoader(db) as loader:
        info = loader.get_table_info("order")
        assert [c["name"] for c in info["columns"]] == ["order_id", "amount"]
        prof = loader.profile_table("order")
        assert prof["row_count"] == 2

