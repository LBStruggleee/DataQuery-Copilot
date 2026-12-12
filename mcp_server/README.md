# DataQuery-Copilot 只读 MCP Server（OPT-07）

通过标准 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 将本地 SQLite 单表与多表自然语言查数能力以**纯只读工具**形式开放给 Cursor、Claude Desktop、Antigravity 等支持 MCP 的 AI 客户端（同时兼容官方 Python SDK `mcp 2.x` 的 `MCPServer` 与 `mcp 1.x` 的 `FastMCP`）。

## 安装与启动

`mcp` 为可选依赖，不影响现有 CLI / Web 核心环境安装：

```powershell
pip install -e ".[mcp]"
dataquery-mcp --db data/query.db
# 或直接以模块方式启动：
python -m mcp_server.server --db data/query.db --transport stdio
```

需在项目根目录 `.env` 或环境中配置与主引擎相同的 LLM 密钥：

- `LLM_API_KEY`（或 `DEEPSEEK_API_KEY`）
- `LLM_BASE_URL`（可选，默认 `https://api.deepseek.com/v1`）
- `MODEL_NAME`（可选，默认 `deepseek-chat`）
- `DB_PATH`（可选，默认 `data/query.db`）

## 客户端接入示例（`mcp.json` / `claude_desktop_config.json`）

```json
{
  "mcpServers": {
    "dataquery-copilot": {
      "command": "python",
      "args": ["-m", "mcp_server.server", "--db", "d:/DataQuery-Copilot/data/query.db"],
      "env": {
        "LLM_API_KEY": "your_api_key_here",
        "LLM_BASE_URL": "https://api.deepseek.com/v1",
        "MODEL_NAME": "deepseek-chat"
      }
    }
  }
}
```

## 暴露工具（全部只读）

| 工具名 | 参数 | 说明 |
| :--- | :--- | :--- |
| `list_datasets` | 无 | 返回默认 `orders` 表及已注册数据集列表 |
| `describe_dataset` | `dataset_id="orders"`, `dataset_ids=None` | 返回单表或多表字段详情、Profiling 采样、Glossary 术语词典与关联关系 |
| `check_answerable` | `question`, `dataset_id="orders"`, `dataset_ids=None` | 基于列名、枚举样本与词典做零 LLM 轻量可行性预判与缺失概念提示 |
| `ask_dataset` | `question`, `dataset_id="orders"`, `dataset_ids=None`, `clean_result=True` | 调用 `QueryEngine` 执行单表或多表联查（最多返回 100 行，附带 `sql`、`chart_hint`、`probed`、`tables_used`） |

## 安全边界

1. 不暴露任何上传、建表、修改 Glossary/Relations 或写入数据库的工具。
2. 所有 SQL 查询均经过 `sqlglot` AST 只读拦截 + SQLite `set_authorizer` 目标表白名单 + 单次查询行数截断（`MCP_MAX_ROWS = 100`）与执行超时中断。
