"""Phase 3B 多表 API v1、批量导入与关系管理单元测试（OPT-10）。"""

import io
import sqlite3

import pandas as pd
import pytest


def _make_multisheet_xlsx() -> bytes:
    pytest.importorskip("openpyxl")
    buf = io.BytesIO()
    users = pd.DataFrame(
        {
            "user_id": list(range(101, 131)),
            "user_name": [f"U{i}" for i in range(101, 131)],
            "city": ["北京" if i % 2 == 0 else "上海" for i in range(101, 131)],
        }
    )
    orders = pd.DataFrame(
        {
            "order_id": list(range(1001, 1031)),
            "user_id": [101 + (i % 10) for i in range(30)],
            "amount": [100.0 + i for i in range(30)],
        }
    )
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        users.to_excel(writer, sheet_name="users", index=False)
        orders.to_excel(writer, sheet_name="orders", index=False)
    return buf.getvalue()


def _make_sqlite_bytes(tmp_path) -> bytes:
    src = tmp_path / "source.sqlite"
    conn = sqlite3.connect(str(src))
    try:
        conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, city TEXT)")
        conn.execute(
            "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL, "
            "FOREIGN KEY(user_id) REFERENCES users(user_id))"
        )
        conn.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE VIEW v_orders AS SELECT * FROM orders")
        conn.execute(
            "CREATE TRIGGER tr_noop AFTER INSERT ON users BEGIN SELECT 1; END;"
        )
        conn.executemany(
            "INSERT INTO users VALUES (?, ?)",
            [(i, "北京" if i % 2 == 0 else "上海") for i in range(1, 26)],
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [(100 + i, (i % 10) + 1, 50.0 + i) for i in range(1, 26)],
        )
        conn.commit()
    finally:
        conn.close()
    return src.read_bytes()


def test_init_dataset_tables_migrates_group_id_and_cascade_cleanup(tmp_path):
    from api.datasets import (
        init_dataset_tables,
        list_relations,
        register_upload,
        remove_dataset,
        replace_relations,
    )

    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE datasets (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
            "table_name TEXT NOT NULL, rows INTEGER NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.commit()
    finally:
        conn.close()

    init_dataset_tables(db)
    conn = sqlite3.connect(db)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(datasets)").fetchall()}
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        conn.close()

    assert "group_id" in cols
    assert "profile_json" in cols
    assert "dataset_relations" in tables

    d1 = register_upload(db, "a.csv", b"user_id,name\n1,A\n2,B\n")
    d2 = register_upload(db, "b.csv", b"order_id,user_id\n10,1\n20,2\n")
    replace_relations(
        db,
        [
            {
                "left_dataset_id": d2["id"],
                "left_col": "user_id",
                "right_dataset_id": d1["id"],
                "right_col": "user_id",
                "cardinality": "N:1",
            }
        ],
    )
    assert len(list_relations(db)) == 1
    remove_dataset(db, d1["id"], d1["table_name"])
    assert list_relations(db) == []


def test_import_multisheet_xlsx_and_auto_relations(api_test_client):
    from api.main import get_query_service
    from api.services import DataQueryService

    with api_test_client() as client:
        client.app.dependency_overrides[get_query_service] = lambda: DataQueryService(client.db)
        resp = client.post(
            "/api/v1/datasets/import",
            files={
                "file": (
                    "shop.xlsx",
                    _make_multisheet_xlsx(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["group_id"].startswith("grp_")
        assert len(data["datasets"]) == 2
        assert len(data["relations"]) >= 1
        assert data["relations"][0]["source"] == "inferred"

        ds_ids = ",".join(item["id"] for item in data["datasets"])
        ws = client.get(f"/api/v1/workspace/schema?datasets={ds_ids}")
        assert ws.status_code == 200
        ws_data = ws.json()["data"]
        assert len(ws_data["tables"]) == 2
        assert len(ws_data["relations"]) >= 1


def test_import_sqlite_isolated_fks_and_validation(api_test_client, tmp_path):
    raw_sqlite = _make_sqlite_bytes(tmp_path)
    with api_test_client() as client:
        ok = client.post(
            "/api/v1/datasets/import",
            files={"file": ("store.sqlite", raw_sqlite, "application/x-sqlite3")},
        )
        assert ok.status_code == 200, ok.text
        body = ok.json()["data"]
        names = [d["name"] for d in body["datasets"]]
        assert sorted(names) == ["store.sqlite::orders", "store.sqlite::users"]
        assert any(r["source"] == "fk" for r in body["relations"])

        # 伪造魔数头的 .sqlite 必须拒绝 422
        bad = client.post(
            "/api/v1/datasets/import",
            files={"file": ("fake.sqlite", b"not-a-sqlite-header", "application/octet-stream")},
        )
        assert bad.status_code == 422
        assert bad.json()["code"] == "UPLOAD_REJECTED"


def test_import_quota_rollback(api_test_client, tmp_path):
    from api.datasets import list_datasets

    raw_sqlite = _make_sqlite_bytes(tmp_path)
    # 日配额仅 1，而导入在预检阶段通过后于 charge_quota 时若模拟超限应整组回滚；
    # 先测试配额耗尽前提前拦截 429
    with api_test_client(key_kwargs={"daily_quota": 1}) as client:
        first = client.post(
            "/api/v1/datasets/import",
            files={"file": ("store.sqlite", raw_sqlite, "application/x-sqlite3")},
        )
        assert first.status_code == 200
        second = client.post(
            "/api/v1/datasets/import",
            files={"file": ("store2.sqlite", raw_sqlite, "application/x-sqlite3")},
        )
        assert second.status_code == 429
        assert len(list_datasets(client.db)) == 2


def test_relations_crud_and_validation(api_test_client):
    with api_test_client(with_header=False) as anon:
        assert anon.get("/api/v1/relations").status_code == 401
        assert anon.put("/api/v1/relations", json={"items": []}).status_code == 401

    with api_test_client() as client:
        imp = client.post(
            "/api/v1/datasets/import",
            files={
                "file": (
                    "shop.xlsx",
                    _make_multisheet_xlsx(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        datasets = imp.json()["data"]["datasets"]
        u_id, o_id = datasets[0]["id"], datasets[1]["id"]

        put_ok = client.put(
            "/api/v1/relations",
            json={
                "scope_datasets": [u_id, o_id],
                "items": [
                    {
                        "left_dataset_id": o_id,
                        "left_col": "user_id",
                        "right_dataset_id": u_id,
                        "right_col": "user_id",
                        "cardinality": "N:1",
                        "source": "manual",
                    }
                ],
            },
        )
        assert put_ok.status_code == 200, put_ok.text
        assert len(put_ok.json()["data"]) == 1
        assert put_ok.json()["data"][0]["source"] == "manual"

        got = client.get(f"/api/v1/relations?datasets={u_id},{o_id}")
        assert got.status_code == 200
        assert len(got.json()["data"]) == 1

        # 不存在的物理列 -> 422
        bad_col = client.put(
            "/api/v1/relations",
            json={
                "items": [
                    {
                        "left_dataset_id": o_id,
                        "left_col": "no_such_col",
                        "right_dataset_id": u_id,
                        "right_col": "user_id",
                        "cardinality": "N:1",
                    }
                ]
            },
        )
        assert bad_col.status_code == 422


def test_query_v1_multi_table_dispatch_and_validation(api_test_client, monkeypatch):
    import api.services as services_module
    from api.main import get_query_service
    from api.services import DataQueryService

    with api_test_client() as client:
        imp = client.post(
            "/api/v1/datasets/import",
            files={
                "file": (
                    "shop.xlsx",
                    _make_multisheet_xlsx(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        ds = imp.json()["data"]["datasets"]
        u_id, o_id = ds[0]["id"], ds[1]["id"]

        # 覆盖为真实 DataQueryService，仅 mock QueryEngine.ask 校验路由参数与多表返回字段
        real_service = DataQueryService(client.db)
        client.app.dependency_overrides[get_query_service] = lambda: real_service

        seen_kwargs: list[dict] = []

        class MockMultiEngine:
            def __init__(self, **kwargs):
                seen_kwargs.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def ask(self, question, clean_result=True, max_retries=2):
                return {
                    "question": question,
                    "sql": "SELECT u.city, SUM(o.amount) AS total FROM orders o JOIN users u ON o.user_id = u.user_id GROUP BY u.city",
                    "data": pd.DataFrame({"city": ["北京", "上海"], "total": [100.0, 200.0]}),
                    "row_count": 2,
                    "execution_time": 0.02,
                    "valid": True,
                    "error": None,
                    "error_code": None,
                    "retries": 0,
                    "from_cache": False,
                    "tables_used": seen_kwargs[-1].get("table_names", []),
                    "fanout_warning": "测试扇出提醒",
                }

        monkeypatch.setattr(services_module, "QueryEngine", MockMultiEngine)

        res = client.post(
            "/api/v1/query",
            json={"question": "按城市统计金额", "datasets": [u_id, o_id]},
        )
        assert res.status_code == 200, res.text
        qdata = res.json()["data"]
        assert len(qdata["tables_used"]) == 2
        assert qdata["fanout_warning"] == "测试扇出提醒"
        assert len(seen_kwargs[-1]["table_names"]) == 2

        # 空列表与超 10 表 -> 422
        empty_res = client.post("/api/v1/query", json={"question": "q", "datasets": []})
        assert empty_res.status_code == 422
        too_many = client.post(
            "/api/v1/query",
            json={"question": "q", "datasets": [f"id_{i}" for i in range(11)]},
        )
        assert too_many.status_code == 422
