"""
LLMClient 单元测试 — 只测不需要 API 调用的方法

覆盖:
- validate_sql: SQL 安全校验
- _extract_sql: SQL 提取
- 超时/重试配置
- fix_sql 失败历史与调温
- print → logging
"""
import logging
from types import SimpleNamespace

import pytest

from src.llm_client import LLMClient


@pytest.fixture
def client():
    """实例化 LLMClient（用测试 key，不调用 API）"""
    return LLMClient(api_key="test_key")


def _fake_llm_response(content: str) -> SimpleNamespace:
    """构造 OpenAI SDK 形状的假响应"""
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _patch_chat(client, monkeypatch, captured: dict, content: str):
    """用假 create 替换 SDK 调用，并捕获调用参数"""
    def fake_create(**kwargs):
        captured.update(kwargs)
        return _fake_llm_response(content)

    monkeypatch.setattr(
        client,
        "client",
        SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))),
    )


class TestValidateSql:
    """SQL 安全校验测试"""

    def test_valid_select(self, client):
        assert client.validate_sql("SELECT * FROM orders") is True

    def test_valid_select_with_where(self, client):
        assert client.validate_sql("SELECT * FROM orders WHERE amount > 100") is True

    def test_valid_with_clause(self, client):
        sql = "WITH t AS (SELECT * FROM orders) SELECT * FROM t"
        assert client.validate_sql(sql) is True

    def test_block_insert(self, client):
        assert client.validate_sql("INSERT INTO orders VALUES (1, 'A')") is False

    def test_block_update(self, client):
        assert client.validate_sql("UPDATE orders SET amount = 100") is False

    def test_block_delete(self, client):
        assert client.validate_sql("DELETE FROM orders") is False

    def test_block_drop(self, client):
        assert client.validate_sql("DROP TABLE orders") is False

    def test_block_create(self, client):
        assert client.validate_sql("CREATE TABLE test (id INT)") is False

    def test_block_truncate(self, client):
        assert client.validate_sql("TRUNCATE TABLE orders") is False

    def test_block_sql_injection_in_string(self, client):
        """测试字符串中包含 DROP 但不应被拦截（正常的 SELECT）"""
        sql = "SELECT 'DROP TABLE' as comment FROM orders"
        assert client.validate_sql(sql) is True

    def test_block_drop_after_semicolon(self, client):
        """测试分号后跟 DROP（SQL 注入常见手法）"""
        sql = "SELECT * FROM orders; DROP TABLE orders"
        assert client.validate_sql(sql) is False

    def test_created_at_column_not_blocked(self, client):
        """测试 created_at 列名不应被 CREATE 误命中"""
        sql = "SELECT created_at FROM orders"
        assert client.validate_sql(sql) is True

    def test_block_multi_statement(self, client):
        """P2-04: 分号分隔的多语句显式拒绝（不再依赖 sqlite3 单语句限制打回）"""
        assert client.validate_sql("SELECT 1; SELECT 2") is False

    def test_block_stacked_pragma(self, client):
        """P2-04: SELECT 后拼接 PRAGMA 被拒绝"""
        assert client.validate_sql("SELECT 1; PRAGMA table_info(orders)") is False

    def test_trailing_semicolon_allowed(self, client):
        """P2-04: 结尾分号（单语句）不受影响"""
        assert client.validate_sql("SELECT * FROM orders;") is True

    def test_semicolon_inside_string_allowed(self, client):
        """P2-04: 字符串字面量内的分号不算语句分隔"""
        sql = "SELECT 'a;b' AS v FROM orders"
        assert client.validate_sql(sql) is True

    def test_leading_comment_allowed(self, client):
        """P2-14: 移除死代码后，注释前缀的 SQL 仍然放行"""
        sql = "-- 查询订单\nSELECT * FROM orders"
        assert client.validate_sql(sql) is True

    # ── P2-32: 双引号内容剥离（SQLite DQS / 标识符）──────────────────

    def test_double_quoted_dqs_string_not_blocked(self, client):
        """P2-32: 双引号回退字符串字面量内的危险词不再误伤（评估报告实测用例）"""
        assert client.validate_sql('SELECT "delete" FROM t') is True

    def test_double_quoted_identifier_not_blocked(self, client):
        """P2-32: 双引号标识符（含 WHERE "col"=1）剥离后词边界匹配不变"""
        assert client.validate_sql('SELECT * FROM t WHERE "col"=1') is True
        assert client.validate_sql('SELECT "order_id", "amount" FROM "orders"') is True

    def test_double_quoted_mixed_single_quotes(self, client):
        """P2-32: 双引号内含单引号的内容整体剥离，不产生误判"""
        assert client.validate_sql('SELECT "it\'s ok" FROM t') is True

    def test_double_quoted_does_not_hide_real_danger(self, client):
        """P2-32: 剥离只影响引号内内容——引号外的危险动词/多语句依旧拦截"""
        assert client.validate_sql('INSERT INTO t ("a") VALUES (1)') is False
        assert client.validate_sql('SELECT * FROM t; DELETE FROM t') is False

    # ── P2-35: 多语句 PRAGMA / ATTACH 场景 ───────────────────────────

    def test_block_stacked_attach(self, client):
        """P2-35: SELECT 后拼接 ATTACH 被多语句校验拒绝"""
        assert client.validate_sql("SELECT 1; ATTACH DATABASE 'x.db' AS x") is False

    def test_block_stacked_detach(self, client):
        """P2-35: SELECT 后拼接 DETACH 被拒绝"""
        assert client.validate_sql("SELECT 1; DETACH DATABASE x") is False

    def test_block_stacked_pragma_with_newline(self, client):
        """P2-35: 分号+换行后跟 PRAGMA 同样被多语句校验拒绝"""
        assert client.validate_sql("SELECT 1;\nPRAGMA journal_mode") is False

    def test_block_bare_pragma(self, client):
        """P2-35: 单条 PRAGMA 不以 SELECT/WITH 开头，直接拒绝"""
        assert client.validate_sql("PRAGMA journal_mode=WAL") is False

    def test_block_bare_attach(self, client):
        """P2-35: 单条 ATTACH 直接拒绝（ATTACH 在禁用词表）"""
        assert client.validate_sql("ATTACH DATABASE 'x.db' AS x") is False


class TestExtractSql:
    """SQL 提取测试"""

    def test_extract_from_sql_codeblock(self, client):
        raw = "这是结果：\n```sql\nSELECT * FROM orders\n```\n"
        sql = client._extract_sql(raw)
        assert sql == "SELECT * FROM orders"

    def test_extract_from_plain_codeblock(self, client):
        raw = "```\nSELECT 1\n```"
        sql = client._extract_sql(raw)
        assert sql == "SELECT 1"

    def test_extract_plain_select(self, client):
        raw = "SELECT * FROM orders WHERE amount > 100;"
        sql = client._extract_sql(raw)
        assert "SELECT" in sql
        assert "orders" in sql

    def test_extract_multiline_sql(self, client):
        raw = "```sql\nSELECT category,\n       SUM(amount)\nFROM orders\nGROUP BY category\n```"
        sql = client._extract_sql(raw)
        assert "category" in sql
        assert "GROUP BY" in sql


class TestTimeoutConfig:
    """P1-04/P2-11: 显式超时 + SDK 内建重试"""

    def test_default_timeout_30s(self):
        """P1-04: 默认超时 30s（排除环境变量干扰）"""
        import os
        saved = os.environ.pop("LLM_TIMEOUT_SECONDS", None)
        try:
            c = LLMClient(api_key="test_key")
            assert c.timeout == 30.0
            assert c.client.timeout == 30.0
        finally:
            if saved is not None:
                os.environ["LLM_TIMEOUT_SECONDS"] = saved

    def test_sdk_max_retries_2(self, client):
        """P2-11: SDK 内建重试覆盖瞬时故障（连接错误/429/5xx）"""
        assert client.client.max_retries == 2

    def test_explicit_timeout_param(self):
        c = LLMClient(api_key="test_key", timeout=5)
        assert c.timeout == 5
        assert c.client.timeout == 5

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "7.5")
        c = LLMClient(api_key="test_key")
        assert c.timeout == 7.5

    def test_env_invalid_value_rejected(self, monkeypatch):
        monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "abc")
        with pytest.raises(ValueError):
            LLMClient(api_key="test_key")

    def test_env_negative_value_rejected(self, monkeypatch):
        monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "-1")
        with pytest.raises(ValueError):
            LLMClient(api_key="test_key")


class TestFixSql:
    """P2-12: fix_sql 携带历次失败历史并逐步调温"""

    def test_prompt_includes_history_and_raises_temperature(self, client, monkeypatch):
        captured = {}
        _patch_chat(client, monkeypatch, captured, "```sql\nSELECT 1\n```")
        history = [
            {"sql": "SELECT bad1 FROM orders", "error": "no such column: bad1"},
            {"sql": "SELECT bad2 FROM orders", "error": "no such column: bad2"},
        ]

        sql = client.fix_sql(
            "问题", "schema",
            "SELECT bad3 FROM orders",
            "no such column: bad3",
            history=history,
        )

        assert sql == "SELECT 1"
        user_prompt = captured["messages"][1]["content"]
        assert "bad1" in user_prompt  # 历次失败 SQL 进入 prompt
        assert "bad2" in user_prompt
        assert "bad3" in user_prompt  # 最新失败仍在
        assert "no such column: bad1" in user_prompt  # 错误摘要进入 prompt
        assert captured["temperature"] == pytest.approx(0.4)  # 逐步调温

    def test_prompt_without_history_keeps_low_temperature(self, client, monkeypatch):
        captured = {}
        _patch_chat(client, monkeypatch, captured, "```sql\nSELECT 1\n```")

        client.fix_sql("问题", "schema", "SELECT bad FROM orders", "err")

        user_prompt = captured["messages"][1]["content"]
        assert "历次失败的尝试" not in user_prompt
        assert captured["temperature"] == pytest.approx(0.1)


class TestLogging:
    """P2-10: 调试信息走 logging，不再 print 到 stdout"""

    def test_generate_sql_logs_not_prints(self, client, monkeypatch, caplog, capsys):
        captured = {}
        _patch_chat(client, monkeypatch, captured, "```sql\nSELECT 42\n```")

        with caplog.at_level(logging.DEBUG, logger="src.llm_client"):
            sql = client.generate_sql("问题", "schema")

        assert sql == "SELECT 42"
        assert any("SELECT 42" in r.message for r in caplog.records)
        captured_out = capsys.readouterr()
        assert captured_out.out == ""  # stdout 不再有 [DEBUG] 打印

    def test_fix_sql_logs_not_prints(self, client, monkeypatch, caplog, capsys):
        captured = {}
        _patch_chat(client, monkeypatch, captured, "```sql\nSELECT fixed\n```")

        with caplog.at_level(logging.DEBUG, logger="src.llm_client"):
            sql = client.fix_sql("问题", "schema", "SELECT bad", "err")

        assert sql == "SELECT fixed"
        assert any("fixed" in r.message for r in caplog.records)
        assert capsys.readouterr().out == ""


class TestEnvAndPromptV2:
    """§0.4 #3 + OPT-04: 通用环境变量、去硬编码 Prompt、Glossary 注入与拒答提取。"""

    def test_generic_llm_env_vars_precedence_and_fallback(self, monkeypatch):
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("LLM_BASE_URL", raising=False)

        monkeypatch.setenv("LLM_API_KEY", "generic_key")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "legacy_key")
        monkeypatch.setenv("LLM_BASE_URL", "https://custom.example.com/v1")
        c1 = LLMClient()
        assert c1.api_key == "generic_key"
        assert c1.base_url == "https://custom.example.com/v1"

        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("LLM_BASE_URL", raising=False)
        monkeypatch.setenv("DEEPSEEK_API_KEY", "legacy_key")
        c2 = LLMClient()
        assert c2.api_key == "legacy_key"
        assert c2.base_url == "https://api.deepseek.com/v1"

    def test_system_prompt_has_no_hardcoded_orders_example_and_injects_glossary(self, client):
        prompt_no_glossary = client._build_system_prompt("表: attendance (emp_id TEXT)")
        assert "FROM orders" not in prompt_no_glossary
        assert "SUM(amount)" not in prompt_no_glossary
        assert "业务口径与术语定义 (GLOSSARY)" not in prompt_no_glossary
        assert "-- UNANSWERABLE:" in prompt_no_glossary

        prompt_with_glossary = client._build_system_prompt(
            "表: attendance (emp_id TEXT)",
            glossary_text="- 迟到率: 当月迟到次数/总考勤天数",
        )
        assert "业务口径与术语定义 (GLOSSARY)" in prompt_with_glossary
        assert "迟到率" in prompt_with_glossary

    def test_extract_sql_supports_unanswerable_and_with_cte(self, client):
        raw_unans = "```sql\n-- UNANSWERABLE: 表中缺少广告ROI字段\n```"
        assert client._extract_sql(raw_unans) == "-- UNANSWERABLE: 表中缺少广告ROI字段"

        raw_plain_unans = "抱歉，无法计算。\n-- UNANSWERABLE: 缺少供应商成本字段"
        assert client._extract_sql(raw_plain_unans) == "-- UNANSWERABLE: 缺少供应商成本字段"

        raw_cte = "WITH t AS (SELECT 1 AS a)\nSELECT * FROM t;"
        assert client._extract_sql(raw_cte) == "WITH t AS (SELECT 1 AS a)\nSELECT * FROM t"
