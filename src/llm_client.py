"""
LLM 客户端 - LLM Client

封装 DeepSeek API 调用（兼容 OpenAI 接口格式），
负责 Prompt 工程和 SQL 生成。

支持模型:
- DeepSeek (deepseek-chat) — 默认，性价比高
- 也可替换为任何兼容 OpenAI 接口的模型
"""

import logging
import os
import re
from typing import Optional

from dotenv import load_dotenv
from openai import OpenAI

from .sql_guard import check_read_query, validate_sql_regex

load_dotenv()

logger = logging.getLogger(__name__)

# 单次 LLM 调用超时（秒），可用环境变量 LLM_TIMEOUT_SECONDS 覆盖
DEFAULT_TIMEOUT_SECONDS = 30.0
# 默认 OpenAI 兼容 API 地址，可用环境变量 LLM_BASE_URL 覆盖
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
# SDK 内建重试：连接错误/408/429/5xx 自动指数退避重试（瞬时故障容错）
SDK_MAX_RETRIES = 2


def _resolve_timeout(explicit: Optional[float]) -> float:
    """解析超时配置：显式参数优先，其次环境变量，最后默认值"""
    if explicit is not None:
        return float(explicit)
    raw = os.getenv("LLM_TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f"环境变量 LLM_TIMEOUT_SECONDS 必须是数字，当前值: {raw!r}"
        ) from None
    if value <= 0:
        raise ValueError(f"环境变量 LLM_TIMEOUT_SECONDS 必须为正数，当前值: {raw!r}")
    return value


class LLMClient:
    """LLM 客户端：自然语言 -> SQL"""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
    ):
        self.api_key: str = api_key or os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or ""
        self.model: str = model or os.getenv("MODEL_NAME") or "deepseek-chat"
        self.base_url: str = base_url or os.getenv("LLM_BASE_URL") or DEFAULT_BASE_URL
        # 显式超时（默认 30s，环境变量 LLM_TIMEOUT_SECONDS 可覆盖），
        # 避免 SDK 默认 600s 的挂起把线程池 worker 长时间占死
        self.timeout = _resolve_timeout(timeout)

        if not self.api_key or self.api_key == "your_api_key_here":
            raise ValueError(
                "请先配置 API Key！\n"
                "1. 复制 .env.example 为 .env\n"
                "2. 在 .env 中填入你的 LLM_API_KEY 或 DEEPSEEK_API_KEY\n"
                "3. DeepSeek 注册地址: https://platform.deepseek.com"
            )

        self.client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=SDK_MAX_RETRIES,
        )

    def generate_sql(
        self,
        question: str,
        schema_text: str,
        glossary_text: Optional[str] = None,
        examples_text: Optional[str] = None,
    ) -> str:
        """
        根据自然语言问题和数据库 schema 生成 SQL

        Args:
            question: 用户的自然语言问题，如"上个月销售额最高的品类"
            schema_text: 数据库表结构描述（来自 DataLoader.get_schema_text）
            glossary_text: 可选业务口径与术语定义文本（OPT-04）
            examples_text: 可选参考标准查询样例文本（OPT-12 / OPT-14）

        Returns:
            SQL 查询语句字符串
        """
        system_prompt = self._build_system_prompt(
            schema_text, glossary_text=glossary_text, examples_text=examples_text
        )
        user_prompt = self._build_user_prompt(question)

        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,  # 低温度保证输出稳定
            max_tokens=2000,
        )

        raw_output = (response.choices[0].message.content or "").strip()
        sql = self._extract_sql(raw_output)

        # 调试信息走 logging（debug 级别），避免 API 服务下混入服务器日志/泄露内容
        logger.debug("LLM 原始返回:\n%s", raw_output)
        logger.debug("提取的 SQL:\n%s", sql)

        return sql

    def _build_system_prompt(
        self,
        schema_text: str,
        glossary_text: Optional[str] = None,
        examples_text: Optional[str] = None,
    ) -> str:
        """
        构建 System Prompt — Prompt 工程的核心（OPT-04 精简无硬编码示例 + Glossary 注入 + Verified Examples + 拒答边界）
        """
        cleaned_glossary = (glossary_text or "").strip()
        glossary_block = (
            f"\n业务口径与术语定义 (GLOSSARY)：\n{cleaned_glossary}\n"
            if cleaned_glossary
            else ""
        )
        cleaned_examples = (examples_text or "").strip()
        examples_block = (
            f"\n参考标准查询样例 (VERIFIED EXAMPLES):\n{cleaned_examples}\n"
            if cleaned_examples
            else ""
        )
        return (
            "你是一个专业的 SQLite 只读数据分析师。\n\n"
            "数据库表结构如下：\n"
            f"{schema_text}\n"
            f"{glossary_block}"
            f"{examples_block}\n"
            "请根据用户的问题与表结构，生成对应的 SQLite 查询语句。\n\n"
            "规则：\n"
            "1. 只生成单条只读 SQLite 查询语句（SELECT 或 WITH ... SELECT），禁止 INSERT/UPDATE/DELETE/DROP/PRAGMA/ATTACH 等任何修改或系统操作\n"
            "2. 日期时间处理优先使用 strftime() 或 date() 函数\n"
            "3. 输出列形状：只 SELECT 问题明确请求的列并按提问出现顺序排列；未明确要求统计汇总或 Top-N 时不要擅自增加 GROUP BY 或 LIMIT\n"
            "4. 口径优先：若 GLOSSARY 中定义了相关业务术语，严格按其 sql_expr 或业务定义计算\n"
            "5. 不可回答边界：当问题所需核心实体、维度或指标在表结构及 GLOSSARY 中均完全缺失且无法合理映射或计算时，严禁编造列名，仅返回单行注释 `-- UNANSWERABLE: <简要缺失原因>`\n"
            "6. 只返回纯 SQL 语句（或上述 `-- UNANSWERABLE:` 注释），不要附带多余解释或尾部注释，用 ```sql 代码块包裹"
        )

    def _build_user_prompt(self, question: str) -> str:
        """构建用户消息"""
        return f"问题: {question}"

    def _extract_sql(self, raw_output: str) -> str:
        """
        从 LLM 输出中提取 SQL 语句

        支持:
        - ```sql ... ``` 代码块
        - 纯 SQL 文本
        """
        # 尝试匹配 ```sql ... ``` 代码块
        pattern = r"```sql\s*(.*?)\s*```"
        match = re.search(pattern, raw_output, re.DOTALL)
        if match:
            return match.group(1).strip()

        # 尝试匹配 ``` ... ``` 代码块
        pattern = r"```\s*(.*?)\s*```"
        match = re.search(pattern, raw_output, re.DOTALL)
        if match:
            return match.group(1).strip()

        # 如果没有代码块，优先识别约定拒答注释 -- UNANSWERABLE: ...
        stripped_raw = raw_output.strip()
        for line in stripped_raw.splitlines():
            line_s = line.strip()
            if re.match(r"^--\s*UNANSWERABLE\s*:", line_s, re.IGNORECASE):
                return line_s

        # 否则尝试直接提取 SELECT / WITH 语句（兼容前导注释）
        lines = stripped_raw.split("\n")
        sql_lines = []
        in_sql = False
        for line in lines:
            stripped = line.strip()
            upper = stripped.upper()
            if (
                upper.startswith("SELECT")
                or upper.startswith("WITH")
                or stripped.startswith("--")
            ):
                in_sql = True
            if in_sql:
                sql_lines.append(line)
                if stripped.endswith(";"):
                    break

        if sql_lines:
            return "\n".join(sql_lines).strip().rstrip(";")

        # 最后兜底：返回原始输出
        return stripped_raw

    def validate_sql(self, sql: str) -> bool:
        """
        SQL 安全校验 — 防止非查询语句执行

        默认使用 sqlglot AST 只读校验（OPT-02），设置 DQC_SQLGLOT_GUARD_ENABLED=0 可回退正则校验。

        Returns:
            True 如果是安全的单条 SELECT / WITH 查询语句
        """
        if os.getenv("DQC_SQLGLOT_GUARD_ENABLED", "1") != "0":
            return check_read_query(sql).valid
        return validate_sql_regex(sql)

    def fix_sql(
        self,
        question: str,
        schema_text: str,
        failed_sql: str,
        error_message: str,
        history: Optional[list] = None,
        glossary_text: Optional[str] = None,
        examples_text: Optional[str] = None,
    ) -> str:
        """
        SQL 自动修正 — 当执行失败时，把错误信息回传给 LLM 让它修正

        这是容错设计的核心：不依赖人工介入，系统自动从错误中恢复。

        Args:
            question: 原始自然语言问题
            schema_text: 表结构描述
            failed_sql: 执行失败的 SQL（最近一次）
            error_message: 数据库返回的错误信息
            history: 历次失败的尝试列表，元素为 {"sql": ..., "error": ...}，
                     会写入 prompt 避免修正时原样重放旧写法
            glossary_text: 可选业务口径与术语定义文本（OPT-04）
            examples_text: 可选参考标准查询样例文本（OPT-12 / OPT-14）

        Returns:
            修正后的 SQL 字符串
        """
        system_prompt = self._build_system_prompt(
            schema_text, glossary_text=glossary_text, examples_text=examples_text
        )

        # 历次失败记录（不含当前这次），让 LLM 看到完整的失败轨迹
        prior_attempts = history or []
        history_block = ""
        if prior_attempts:
            lines = ["历次失败的尝试（不要重复这些写法）:"]
            for idx, item in enumerate(prior_attempts, 1):
                lines.append(f"尝试 {idx}:")
                lines.append("```sql")
                lines.append(str(item.get("sql", "")))
                lines.append("```")
                lines.append(f"错误摘要: {item.get('error', '')}")
                lines.append("")
            history_block = "\n".join(lines) + "\n"

        fix_prompt = f"""问题: {question}

之前生成的 SQL 执行失败了，请根据错误信息修正 SQL。

{history_block}最新失败的 SQL:
```sql
{failed_sql}
```

错误信息:
{error_message}

请分析错误原因，避免重复历次尝试中已失败的写法，返回修正后的 SQL。只返回 SQL 语句，用 ```sql 代码块包裹。"""

        # 随失败次数逐步调温：温度 0.1 近似确定性输出，失败原样重放时
        # 需要提高随机性才能跳出重复失败
        temperature = min(0.1 + 0.15 * len(prior_attempts), 0.7)

        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": fix_prompt},
            ],
            temperature=temperature,
            max_tokens=2000,
        )

        raw_output = (response.choices[0].message.content or "").strip()
        sql = self._extract_sql(raw_output)

        logger.debug("LLM 修正后的 SQL:\n%s", sql)
        return sql
