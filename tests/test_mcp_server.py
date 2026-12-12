"""Phase 4 只读 MCP Server 单元测试（OPT-07）。"""

import asyncio
import builtins
import json
import os
import sqlite3
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

from api.datasets import register_upload, replace_glossary, replace_relations
from mcp_server import (
    MCP_MAX_ROWS,
    ask_dataset,
    check_answerable,
    create_mcp_server,
    describe_dataset,
    list_datasets,
)


def _create_sample_orders_db(db_path: str, n_rows: int = 150) -> None:
    conn = sqlite3.connect(db_path)
    try:
        pd.DataFrame(
            {
                "order_id": list(range(1, n_rows + 1)),
                "category": ["电子产品" if i % 2 == 0 else "食品饮料" for i in range(n_rows)],
                "amount": [100.0 + i for i in range(n_rows)],
                "order_status": ["已完成" if i % 5 != 0 else "已取消" for i in range(n_rows)],
            }
        ).to_sql("orders", conn, if_exists="replace", index=False)
        conn.commit()
    finally:
        conn.close()


def test_list_datasets_includes_orders_and_registered_and_missing_db(tmp_path):
    missing_db = str(tmp_path / "missing.db")
    assert list_datasets(missing_db) == []
    assert not (tmp_path / "missing.db").exists()

    db = str(tmp_path / "mcp.db")
    _create_sample_orders_db(db, n_rows=12)
    # 仅存在默认 orders 表时也能只读列出
    only_orders = list_datasets(db)
    assert [d["id"] for d in only_orders] == ["orders"]
    assert only_orders[0]["rows"] == 12

    ds = register_upload(db, "users.csv", b"user_id,city\nU1,Beijing\nU2,Shanghai\n")
    both = list_datasets(db)
    assert [d["id"] for d in both] == ["orders", ds["id"]]
    assert both[1]["rows"] == 2


def test_describe_dataset_single_and_multi_table_with_glossary_and_relations(tmp_path):
    db = str(tmp_path / "desc.db")
    _create_sample_orders_db(db, n_rows=10)
    replace_glossary(
        db,
        "orders",
        [{"term": "valid_gmv", "definition": "排除已取消", "sql_expr": "SUM(amount)"}],
    )

    desc_single = describe_dataset(dataset_id="orders", db_path=db)
    assert len(desc_single["datasets"]) == 1
    assert desc_single["datasets"][0]["row_count"] == 10
    assert desc_single["glossary"][0]["term"] == "valid_gmv"
    assert "category" in desc_single["schema_text"]

    # 注册第二张表并与 orders 建立关联
    users_ds = register_upload(db, "users.csv", b"id,user_id,city\n1,U1,BJ\n2,U2,SH\n")
    items_ds = register_upload(
        db,
        "items.csv",
        b"item_id,user_id,spend\n10,U1,50.0\n11,U2,80.0\n",
    )
    replace_relations(
        db,
        [
            {
                "left_dataset_id": items_ds["id"],
                "left_col": "user_id",
                "right_dataset_id": users_ds["id"],
                "right_col": "user_id",
                "cardinality": "N:1",
                "source": "manual",
            }
        ],
    )
    desc_multi = describe_dataset(dataset_ids=[users_ds["id"], items_ds["id"]], db_path=db)
    assert len(desc_multi["datasets"]) == 2
    assert len(desc_multi["relations"]) == 1
    assert "表间关联关系 (RELATIONS):" in desc_multi["schema_text"]


def test_check_answerable_detects_supported_and_missing_metrics(tmp_path):
    db = str(tmp_path / "chk.db")
    _create_sample_orders_db(db, n_rows=10)
    replace_glossary(
        db,
        "orders",
        [{"term": "有效GMV", "definition": "有效订单销售额", "sql_expr": "SUM(amount)"}],
    )

    ok = check_answerable("统计有效GMV和各个category的amount总额", dataset_id="orders", db_path=db)
    assert ok["answerable"] is True
    assert ok["confidence"] == "high"
    assert "有效GMV" in ok["matched_glossary_terms"]

    missing = check_answerable("每个品类的净利润和广告ROI是多少？", dataset_id="orders", db_path=db)
    assert missing["answerable"] is False
    assert missing["missing_hints"]

    blank = check_answerable("   ", dataset_id="orders", db_path=db)
    assert blank["answerable"] is False


def test_ask_dataset_truncates_at_100_rows_and_isolates_datasets(tmp_path, monkeypatch):
    import mcp_server.server as srv

    db = str(tmp_path / "ask.db")
    _create_sample_orders_db(db, n_rows=150)
    other_ds = register_upload(
        db,
        "products.csv",
        b"sku,title,price\nP1,Phone,1999\nP2,Book,49\n",
    )

    class ScriptedAskEngine:
        seen_kwargs: list[dict] = []

        def __init__(self, **kwargs):
            self.table_name = kwargs["table_name"]
            self.table_names = kwargs.get("table_names") or (self.table_name,)
            self.seen_kwargs.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question, clean_result=True, max_retries=2):
            if self.table_name == "orders":
                df = pd.DataFrame(
                    {
                        "order_id": list(range(1, 151)),
                        "amount": [float(i) for i in range(1, 151)],
                    }
                )
                return {
                    "question": question,
                    "sql": "SELECT order_id, amount FROM orders",
                    "data": df,
                    "row_count": len(df),
                    "execution_time": 0.12,
                    "valid": True,
                    "error": None,
                    "error_code": None,
                    "retries": 0,
                    "probed": False,
                    "tables_used": ["orders"],
                    "fanout_warning": None,
                }
            # 试图跨表访问未授权的 orders 时模拟拦截
            return {
                "question": question,
                "sql": "SELECT * FROM orders",
                "data": None,
                "row_count": 0,
                "execution_time": 0.01,
                "valid": False,
                "error": "SQL 被拒绝：引用了表白名单之外的表 orders",
                "error_code": "EXECUTION_FAILED",
                "retries": 0,
                "probed": False,
                "tables_used": [],
                "fanout_warning": None,
            }

    monkeypatch.setattr(srv, "QueryEngine", ScriptedAskEngine)

    res = ask_dataset("列出全部订单", dataset_id="orders", db_path=db)
    assert res["valid"] is True
    assert res["total_rows"] == 150
    assert res["row_count"] == MCP_MAX_ROWS == 100
    assert len(res["rows"]) == 100
    assert res["truncated"] is True
    assert res["tables_used"] == ["orders"]

    # 指定另一个数据集时，无法越权查默认 orders 表
    isolated = ask_dataset("查订单金额", dataset_id=other_ds["id"], db_path=db)
    assert isolated["valid"] is False
    assert isolated["error_code"] == "EXECUTION_FAILED"
    assert isolated["rows"] == []


def test_ask_dataset_multi_table_join(tmp_path, monkeypatch):
    import mcp_server.server as srv

    db = str(tmp_path / "ask_mt.db")
    u_ds = register_upload(db, "users.csv", b"user_id,city\n1,Beijing\n2,Shanghai\n")
    o_ds = register_upload(db, "sales.csv", b"sale_id,user_id,amount\n10,1,200\n11,2,300\n")

    captured: list[dict] = []

    class MultiMockEngine:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ask(self, question, clean_result=True, max_retries=2):
            return {
                "question": question,
                "sql": "SELECT city, SUM(amount) AS total FROM ... GROUP BY city",
                "data": pd.DataFrame({"city": ["Beijing", "Shanghai"], "total": [200.0, 300.0]}),
                "row_count": 2,
                "execution_time": 0.05,
                "valid": True,
                "error": None,
                "error_code": None,
                "retries": 0,
                "probed": True,
                "tables_used": captured[-1]["table_names"],
                "fanout_warning": None,
            }

    monkeypatch.setattr(srv, "QueryEngine", MultiMockEngine)
    res = ask_dataset(
        "按城市统计销售额",
        dataset_ids=[u_ds["id"], o_ds["id"]],
        db_path=db,
    )
    assert res["valid"] is True
    assert res["chart_hint"] == "bar"
    assert res["probed"] is True
    assert len(res["tables_used"]) == 2
    assert len(captured[-1]["table_names"]) == 2


def test_create_mcp_server_registers_exact_four_readonly_tools_and_handles_missing_dep(
    tmp_path, monkeypatch
):
    # 清理已缓存的 mcp 模块引用，确保无论本地是否安装 mcp 都能隔离测试导入分支
    def _clear_mcp_modules() -> None:
        for mod_name in [m for m in list(sys.modules) if m == "mcp" or m.startswith("mcp.")]:
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    # 1. 未安装可选 mcp 依赖时抛出清晰安装提示
    _clear_mcp_modules()
    real_import = builtins.__import__

    def _block_mcp(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "mcp" or name.startswith("mcp."):
            raise ImportError("No module named 'mcp'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _block_mcp)
    with pytest.raises(RuntimeError, match="pip install"):
        create_mcp_server(db_path=str(tmp_path / "x.db"))

    # 2. 验证 mcp 2.x (mcp.server.mcpserver.MCPServer) 与 mcp 1.x (mcp.server.fastmcp.FastMCP) 双兼容
    monkeypatch.setattr(builtins, "__import__", real_import)

    class FakeMCPApp:
        def __init__(self, name: str):
            self.name = name
            self.tools: dict[str, dict] = {}

        def tool(self, name: str, description: str = ""):
            def _decorator(fn):
                self.tools[name] = {"fn": fn, "description": description}
                return fn

            return _decorator

    db = str(tmp_path / "tool.db")
    _create_sample_orders_db(db, n_rows=5)

    # 2a. mcp 2.x 路径 (MCPServer)
    _clear_mcp_modules()
    fake_mcp_pkg = types.ModuleType("mcp")
    fake_server_pkg = types.ModuleType("mcp.server")
    fake_mcpserver_mod = types.ModuleType("mcp.server.mcpserver")
    fake_mcpserver_mod.MCPServer = FakeMCPApp  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp", fake_mcp_pkg)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_pkg)
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", fake_mcpserver_mod)

    server_v2 = create_mcp_server(db_path=db)
    assert server_v2.name == "dataquery-copilot"
    assert set(server_v2.tools.keys()) == {
        "list_datasets",
        "describe_dataset",
        "check_answerable",
        "ask_dataset",
    }
    listed = server_v2.tools["list_datasets"]["fn"]()
    assert listed[0]["id"] == "orders"
    checked = server_v2.tools["check_answerable"]["fn"](question="销售额是多少？")
    assert checked["answerable"] is True

    # 2b. mcp 1.x 回退路径 (FastMCP)
    _clear_mcp_modules()
    fake_mcp_pkg_v1 = types.ModuleType("mcp")
    fake_server_pkg_v1 = types.ModuleType("mcp.server")
    fake_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fake_fastmcp_mod.FastMCP = FakeMCPApp  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp", fake_mcp_pkg_v1)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_pkg_v1)
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake_fastmcp_mod)

    server_v1 = create_mcp_server(db_path=db)
    assert server_v1.name == "dataquery-copilot"
    assert set(server_v1.tools.keys()) == {
        "list_datasets",
        "describe_dataset",
        "check_answerable",
        "ask_dataset",
    }


def _decode_mcp_tool_result(res):
    is_err = getattr(res, "is_error", None)
    if is_err is None:
        is_err = getattr(res, "isError", False)
    assert not is_err
    sc = getattr(res, "structured_content", None)
    if sc is None:
        sc = getattr(res, "structuredContent", None)
    if sc is not None:
        if isinstance(sc, dict) and list(sc.keys()) == ["result"]:
            return sc["result"]
        return sc
    texts = [
        getattr(c, "text", "")
        for c in (getattr(res, "content", None) or [])
        if getattr(c, "text", None)
    ]
    if len(texts) == 1:
        return json.loads(texts[0])
    return [json.loads(t) for t in texts]


def test_mcp_stdio_real_protocol_roundtrip(tmp_path):
    """真实拉起 MCP Server 子进程通过 stdio 验证只读协议交互（全离线，零 LLM 调用）。"""
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    db = str(tmp_path / "stdio_e2e.db")
    _create_sample_orders_db(db, n_rows=8)
    extra_ds = register_upload(db, "customers.csv", b"user_id,city\nU1,Beijing\nU2,Shanghai\n")
    repo_root = str(Path(__file__).resolve().parents[1])

    async def _roundtrip():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_server.server", "--db", db, "--transport", "stdio"],
            env={**os.environ, "PYTHONUTF8": "1"},
            cwd=repo_root,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init_res = await session.initialize()
                srv_info = getattr(init_res, "server_info", None) or getattr(
                    init_res, "serverInfo", None
                )
                assert getattr(srv_info, "name", None) == "dataquery-copilot"

                tools_res = await session.list_tools()
                assert {t.name for t in tools_res.tools} == {
                    "list_datasets",
                    "describe_dataset",
                    "check_answerable",
                    "ask_dataset",
                }

                listed = _decode_mcp_tool_result(await session.call_tool("list_datasets", {}))
                assert [d["id"] for d in listed] == ["orders", extra_ds["id"]]
                assert listed[0]["rows"] == 8

                desc = _decode_mcp_tool_result(
                    await session.call_tool("describe_dataset", {"dataset_id": "orders"})
                )
                assert desc["datasets"][0]["row_count"] == 8
                assert "category" in desc["schema_text"]

                chk_ok = _decode_mcp_tool_result(
                    await session.call_tool(
                        "check_answerable",
                        {"question": "统计各个category的amount总额", "dataset_id": "orders"},
                    )
                )
                assert chk_ok["answerable"] is True

                chk_no = _decode_mcp_tool_result(
                    await session.call_tool(
                        "check_answerable",
                        {"question": "每个品类的净利润和广告ROI是多少？", "dataset_id": "orders"},
                    )
                )
                assert chk_no["answerable"] is False
                assert chk_no["missing_hints"]

    asyncio.run(_roundtrip())
