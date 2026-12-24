<p align="center">
  <img src="DataQuery-Copilot-logo-icon.png" alt="DataQuery-Copilot logo" width="160" />
</p>

# DataQuery Copilot

> 基于 LLM 的轻量级自然语言查数与多表分析工具 —— 守住本地 SQLite 零配置、低延迟优势，结合确定性数据画像、AST 安全护栏、空结果探针与只读 MCP 能力，实现高准确率 Text-to-SQL 与自动可视化

## 这是什么

一个把「自然语言 → Schema 画像与关系感知 → SQL 安全生成与自愈 → 自动执行 → 数据清洗 → 可视化输出」完整打通的工具。
支持 **CLI / FastAPI HTTP API / React Web 工作台 / 只读 MCP Server** 四种接入方式：业务人员可直接用口语查单表或多表数据，外部 AI 客户端（Cursor、Claude Desktop 等）也可安全挂载本地数据库只读查询。

## 核心优化与实测亮点

借鉴 `NVIDIA/auto-ontology` 的核心确定性工程思想并针对本地 SQLite 单轮链路做轻量化落地（已完成 Phase 1 ~ Phase 7 全量工程能力建设与 Phase 1–4 双基准实测验证）：

- **Schema 富上下文 Profiling（OPT-01）**：入库统一清洗与类型推断（带前导零编号保护），自动生成列级空值率、主键/唯一标识、低基数枚举真实样本、数值/日期极值范围，显著减少模型盲猜别名与列名。
- **`sqlglot` AST 只读安检与幻觉自愈（OPT-02）**：以语法树节点级校验拦截多语句、写/删/锁操作与危险扩展函数；执行前核对物理表/列名并通过 `did you mean` 拼写建议驱动自动修正。
- **空结果自动探针（OPT-03）**：针对命中 `WHERE`/`HAVING` 却返回 0 行或全 `NULL`/`0` 聚集的“假空”结果，自动抽样目标列真实枚举与日期范围并反馈重生成，单次查询最多 1 轮且幂等收敛。
- **业务口径词典 Glossary 与不可回答拦截（OPT-04 / OPT-05）**：支持数据集级业务术语与计算公式配置（`GET/PUT /api/v1/datasets/{dataset_id}/glossary`），识别缺失字段/指标的提问返回 `-- UNANSWERABLE:`（HTTP `422`）避免硬编 SQL；修复时间序列折线图与多列图表误判。
- **全栈多表 JOIN 与扇出防算重（OPT-08 ~ OPT-11）**：支持多 Sheet `.xlsx` 与隔离式只读 `.sqlite`/`.db` 批量导入、显式外键与隐式关联自动推断、多表字段过滤路由、`1:N` / `M:N` JOIN 聚集扇出警告（`fanout_warning`）与 CTE 改写引导，以及 React 工作台 1–10 张表联合勾选与关系维护。
- **只读 MCP Server（OPT-07）**：暴露 `list_datasets` / `describe_dataset` / `check_answerable` / `ask_dataset` 四个纯只读工具，强制表白名单与 100 行截断，同时兼容官方 `mcp 2.x`（`MCPServer`）与 `mcp 1.x`（`FastMCP`），并已完成真实 `stdio` 子进程与大模型端到端联调。
- **语义增强与执行证据链（Phase 5，OPT-12 ~ OPT-14）**：支持已验证标准样例（`verified_examples`）管理与 few-shot 检索注入、发布态业务口径词典扩展（`status` / `synonyms` / `rule_type`），以及查询证据追踪 `trace`（含护栏、探针、扇出事件与口径/样例命中记录）。
- **看板固化与可追溯报告引擎（Phase 6，OPT-15 ~ OPT-16）**：支持将查询 SQL 固定为保存式看板组件并零 LLM 消耗刷新；支持子问题规划、报告生成、数字证据核验（`evidence_check`）与 Markdown 导出，并在 React 工作台提供对应 UI。
- **外部只读连接器与评测扩展（Phase 7，OPT-17 ~ OPT-18）**：提供可选 PostgreSQL / MySQL 只读连接器（`pip install -e ".[postgres]"` / `".[mysql]"`，保持本地 SQLite 零外部依赖默认），并新增标准样例评测集（`eval/datasets/examples_bench.json`）与报告证据核验评测器（`eval/report_eval.py`）。

### 实测评测成绩单（`Sage-S2.1-Flash`）

| 评测基准 | 规模与配置 | 改造前（Baseline） | 改造后（Enhanced） | 关键提升 |
| :--- | :--- | :--- | :--- | :--- |
| **自建 6 类基准**（`eval/datasets/orders_bench.json`） | 36 题（含枚举错配、口径词典、不可回答、趋势图等） | `69.4% (25/36)`<br>假空 `10.0%` \| 均耗时 `16.67s`<br>图表识别 `13/14` | **`97.2% (35/36)`**<br>假空 **`0.0%`** \| 均耗时 **`8.47s`**<br>图表识别 **`14/14`** | 准确率 **`+27.8pp`**<br>假空归零 \| 耗时 **`-49.2%`** |
| **官方 BIRD Dev 公开基准**（`--scoring bird_ex`） | 30 题 / 11 个原生 SQLite 库<br>（8 单表 + 22 多表 JOIN，3 难度各 10 题） | `43.3% (13/30)`<br>假空 `10.0%` \| `SQL_REJECTED=1`<br>均耗时 `32.60s` | **`56.7% (17/30)`**<br>假空 **`0.0%`** \| **`SQL_REJECTED=0`**<br>均耗时 **`24.82s`** | 准确率 **`+13.3pp`**<br>`Regressed=0` \| 耗时 **`-23.9%`**<br>（排除上游超时：`52.0% -> 68.0%`） |

> 深入阅读：面向非实现视角的通俗解读见 [docs/optimization_guide.md](docs/optimization_guide.md)；工程技术规格、模块边界与完整 6 轮实测台账见 [docs/optimization_tech_spec.md](docs/optimization_tech_spec.md)。

## 快速开始

```bash
# 1. 安装运行依赖
pip install -r requirements.txt

# 开发/运行测试时，改用开发依赖
pip install -r requirements-dev.txt

# 也可以通过 pyproject.toml 以可编辑模式安装（加装 mcp 可选支持只读 MCP Server）
pip install -e ".[dev]"
# 如需启用只读 MCP Server（兼容 mcp 1.x / 2.x）：
pip install -e ".[mcp]"

# 2. 配置 API Key
cp .env.example .env
# 编辑 .env 填入 DEEPSEEK_API_KEY（或任意 OpenAI 兼容接口的 LLM_API_KEY + LLM_BASE_URL + MODEL_NAME）

# 3. 生成示例数据
python scripts/generate_sample_data.py

# 4. 启动交互式查询
python -m src.cli interactive

# 或启动前端使用的 HTTP API
uvicorn api.main:app --reload
# API 文档: http://127.0.0.1:8000/docs

# 另开一个终端启动 React 工作台
cd frontend
npm install
npm run dev
# 页面地址: http://127.0.0.1:5173

# 可选：启动只读 MCP Server（供 Cursor / Claude Desktop 等通过 stdio 挂载，详见 mcp_server/README.md）
dataquery-mcp --db data/query.db
# 或：python -m mcp_server.server --db data/query.db --transport stdio

# 可选：运行离线 Execution Accuracy 对比评测（详见 eval/README.md）
python -m eval.run_eval --mode compare --dataset eval/datasets/orders_bench.json

# 示例查询：
# > 上个月销售额最高的品类是什么？
# > 各地区的订单数量分布
# > 用户复购率排名前10的商品
```

## 在线展示与部署

当前仓库已提供前后端分离部署配置，但尚未绑定线上账号或发布虚构地址。部署步骤和环境变量说明见 [docs/deployment.md](docs/deployment.md)。

部署完成后，作品集演示建议固定使用以下真实问题：

- 各品类的销售总额
- 销售额前 5 的商品
- 各地区订单数量和总金额
- 平均订单金额超过 200 的品类

前端页面包含桌面、平板和手机响应式布局；生产构建命令为 `cd frontend && npm ci && npm run build`。

## 功能模块

| 模块 | 文件 | 说明 |
|------|------|------|
| 数据接入层 | `src/data_loader.py` | CSV / 多 Sheet Excel / SQLite 只读访问，统一类型优化、表画像 Profiling、外键读取与多表 Schema 渲染 |
| 数据清洗 | `src/data_cleaner.py` | 缺失值处理、异常值检测、格式标准化 |
| AST 安全护栏 | `src/sql_guard.py` | 基于 `sqlglot` 的只读节点拦截与执行前物理表/列核对（带 `did you mean` 拼写建议） |
| 空结果探针 | `src/empty_probe.py` | 单表/多表 `WHERE`/`HAVING` 假空条件自动反查真实枚举与日期区间 |
| 关联推断 | `src/relation_inferrer.py` | 显式 `PRAGMA` 外键与隐式列名/样本重叠度推断（`1:1` / `N:1` / `1:N` / `M:N`） |
| JOIN 扇出防护 | `src/fanout_guard.py` | 检测 `1:N`/`M:N` 关联下未经降维直接 `SUM`/`AVG`/`COUNT` 导致的算重风险 |
| 智能查询 | `src/query_engine.py` | 自然语言 → 多表 Schema/Glossary → 护栏/扇出纠错 → 空结果探针 → 执行返回 |
| LLM 封装 | `src/llm_client.py` | DeepSeek / OpenAI 兼容 API 调用 + 动态 Prompt 工程 + `-- UNANSWERABLE:` 边界 |
| 可视化 | `src/visualizer.py` | 自动识别 `line` / `bar` / `pie` / `scatter` / `table` 并生成高对比度图表 |
| 命令行 | `src/cli.py` | 交互式 + 单次 + 批量查询 |
| HTTP API | `api/main.py` | 为 Web 前端提供单表/多表查询、多表导入、Glossary 与关系管理接口 |
| 只读 MCP Server | `mcp_server/server.py` | 暴露 4 个纯只读 MCP 工具，支持单/多表与 100 行截断（兼容 `mcp 1.x` / `2.x`） |
| 离线评测套件 | `eval/run_eval.py`、`eval/seed_bird.py`、`eval/report_eval.py` | 双臂对比评测（`orders_bench.json`、`examples_bench.json`）、官方 BIRD 基准 `bird_ex` 评分与报告证据核验评测 |
| 标准样例与证据链 | `src/example_store.py` | 已验证标准样例持久化、相关性检索注入与查询执行轨迹 `trace` 支撑 |
| 看板与可追溯报告 | `src/dashboard_store.py`、`src/report_engine.py` | 保存式看板组件与零 LLM 刷新、子问题报告规划、数字证据核验与 Markdown 导出 |
| 可选外部连接器 | `src/connectors.py` | 可选 PostgreSQL / MySQL 只读连接器（仅按需安装 `postgres` / `mysql` extra） |

## 技术栈

- Python 3.10+
- SQLite（本地存储与隔离只读查询）
- DeepSeek API / OpenAI 兼容接口（LLM）
- `sqlglot`（SQL AST 解析、方言校验与表/列作用域检查）
- MCP Python SDK（可选只读协议扩展，兼容 `mcp 1.x / 2.x`）
- pandas / openpyxl（数据处理与多 Sheet Excel 导入）
- matplotlib（可视化）
- FastAPI（HTTP 服务）
- React + TypeScript + Vite（Web 工作台）

## 项目结构

```
dataquery-copilot/
├── api/
│   ├── main.py             # FastAPI HTTP 入口（路由 + 免鉴权健康探针）
│   ├── models.py           # API 请求/响应与多表契约模型
│   ├── services.py         # 现有核心模块的 HTTP 适配层
│   ├── auth.py             # API Key 鉴权 / 限流 / 日配额
│   ├── datasets.py         # 数据集上传（CSV/多Sheet Excel/.sqlite）、Profiling、Glossary 与关系持久化
│   ├── errors.py           # 统一错误码
│   ├── logjson.py          # 结构化 JSON 日志格式
│   ├── metrics.py          # 内存态请求指标（/api/v1/metrics）
│   └── request_context.py  # request_id 中间件
├── src/
│   ├── __init__.py
│   ├── data_loader.py      # 数据接入、Profiling 画像与多表 Schema 渲染
│   ├── data_cleaner.py     # 数据清洗模块
│   ├── sql_guard.py        # sqlglot AST 只读校验与表/列幻觉纠错
│   ├── empty_probe.py      # 单表/多表空结果过滤条件自动探针
│   ├── relation_inferrer.py# 显式外键与隐式关联发现
│   ├── fanout_guard.py     # JOIN 扇出统计膨胀防护
│   ├── llm_client.py       # LLM 封装 + Glossary/多表 Prompt 工程 + SQL 修正
│   ├── query_engine.py     # 查询引擎（单/多表、缓存、护栏、探针、证据链 trace、日志）
│   ├── example_store.py    # 已验证标准样例存储与 few-shot 检索
│   ├── dashboard_store.py  # 保存式看板与零 LLM 刷新
│   ├── report_engine.py    # 可追溯报告引擎（规划、证据核验、Markdown 导出）
│   ├── connectors.py       # 可选 PostgreSQL / MySQL 只读连接器
│   ├── visualizer.py       # 可视化输出与时间序列识别
│   └── cli.py              # 命令行（交互式 + 单次 + 批量）
├── mcp_server/
│   ├── __init__.py
│   ├── server.py           # 只读 MCP Server（4 个只读工具，支持 stdio/sse/streamable-http）
│   └── README.md           # MCP 安装与客户端接入指南
├── eval/
│   ├── datasets/
│   │   ├── orders_bench.json   # 36 题 6 分类离线基准评测集
│   │   └── examples_bench.json # 标准样例评测集
│   ├── run_eval.py         # 双臂对比评测运行器（strict / bird_ex 评分）
│   ├── report_eval.py      # 报告证据核验与样例评测工具
│   ├── seed_bird.py        # 官方 BIRD Dev SQLite 基准拉取与转换脚本
│   └── README.md           # 离线评测说明
├── scripts/
│   ├── generate_sample_data.py
│   ├── prepare_demo_db.py
│   ├── manage_keys.py      # API Key 签发 / 列表 / 吊销
│   ├── backup_db.py        # SQLite 在线备份（含 WAL，可轮换保留）
│   ├── e2e_up.sh           # E2E 一键入口（bash，Linux/macOS/Git Bash）
│   └── e2e_up.ps1          # E2E 一键入口（Windows PowerShell）
├── frontend/               # React + TypeScript 工作台（支持多表勾选、Schema 折叠搜索、关联维护）
│   ├── src/
│   ├── .env.example        # 前端 API 地址配置示例
│   └── package.json
├── Dockerfile.api          # API 生产镜像
├── render.yaml             # Render 前后端 Blueprint
├── .github/workflows/      # CI：全量后端测试 / lint / 前端构建 / 密钥清扫
├── load/                   # 负载压测脚本（load/soak.py）与说明（load/README.md）
├── tests/                  # 单元测试（pytest，425 个用例）
│   ├── __init__.py
│   ├── conftest.py
│   ├── test_api.py
│   ├── test_api_auth.py
│   ├── test_api_v1.py
│   ├── test_backup_db.py
│   ├── test_ci_gate.py
│   ├── test_cli.py
│   ├── test_data_cleaner.py
│   ├── test_data_loader.py
│   ├── test_datasets.py
│   ├── test_docs_sync.py
│   ├── test_empty_probe.py
│   ├── test_eval_runner.py
│   ├── test_glossary.py
│   ├── test_llm_client.py
│   ├── test_logjson.py
│   ├── test_mcp_server.py
│   ├── test_multi_table.py
│   ├── test_multi_table_api.py
│   ├── test_ops_health.py
│   ├── test_query_engine.py
│   ├── test_soak.py
│   ├── test_sql_guard.py
│   └── test_visualizer.py
├── data/                   # 数据文件
├── output/                 # 输出图表 + 批量报告
├── logs/                   # 查询日志（JSONL）
├── docs/                   # 技术文档（含 optimization_guide.md、optimization_tech_spec.md、deployment.md、v1_contract_proposal.md）
├── questions.txt           # 批量查询示例
├── practice.py             # SQL 刷题练习
├── pyproject.toml          # 项目元数据 + 标准依赖与 CLI/MCP 入口
├── requirements.txt
├── requirements-dev.txt    # 开发/测试依赖
├── .env.example
└── README.md
```

## 开发计划

- [x] 项目骨架搭建
- [x] 数据接入层与 LLM API 对接
- [x] 核心查询闭环、数据清洗与可视化输出
- [x] 批量查询 CLI 与性能优化（查询缓存 + SQL 自动重试 + 查询日志）
- [x] React 工作台、深浅主题、响应式、部署配置与 CI 验证
- [x] Phase 1：Schema 富画像 Profiling + `sqlglot` AST 只读/幻觉安检 + 空结果自动探针
- [x] Phase 2：Prompt 精简重构、数据集 Glossary 口径词典、不可回答拦截、图表增强与离线评测基准
- [x] Phase 3：全栈多表升级（多 Sheet Excel / `.sqlite` 导入、关系推断、多表探针、JOIN 扇出防护、多表 API 与工作台）
- [x] Phase 4：只读 MCP Server 扩展（4 工具 + 兼容 `mcp 1.x / 2.x` + 真实 stdio 协议与大模型端到端联调）
- [x] Phase 5（OPT-12 ~ OPT-14）：已验证标准样例存储/检索、发布态口径词典扩展与查询证据链 `trace`
- [x] Phase 6（OPT-15 ~ OPT-16）：保存式看板（零 LLM 刷新）、可追溯报告引擎（证据核验 + Markdown 导出）与前端工作台 UI
- [x] Phase 7（OPT-17 ~ OPT-18）：可选 PostgreSQL / MySQL 只读连接器与标准样例/报告证据核验评测扩展
- [x] 权威基准验收：官方 BIRD Dev 公开基准单表 + 多表 JOIN 双臂对照（`+13.3pp`，0 退化）
- [x] 单元测试（pytest，425 个测试用例）

## 高级功能

### 精准度优化与可灰度开关
为便于对比评测与随时回滚，核心增强机制均支持环境变量与 `QueryEngine` 构造参数控制（默认全部开启，设 `"0"` 时可退回旧逻辑）：
- `DQC_SCHEMA_PROFILE_ENABLED`（默认 `"1"`）：表级 Profiling 摘要注入。
- `DQC_SQLGLOT_GUARD_ENABLED`（默认 `"1"`）：`sqlglot` AST 只读校验与执行前表/列名称检查。
- `DQC_EMPTY_PROBE_ENABLED`（默认 `"1"`）：空结果/空聚集过滤条件自动探针。
- `DQC_FANOUT_GUARD_ENABLED`（默认 `"1"`）：多表 `1:N`/`M:N` JOIN 扇出统计膨胀风险检测（非阻断式，先尝试自愈改写，再回传 `fanout_warning`）。
- 业务词典与不可回答边界：通过 `GET / PUT /api/v1/datasets/{dataset_id}/glossary` 维护术语口径（单数据集上限 30 条）；遇到表中缺失的核心实体或指标时触发 `-- UNANSWERABLE:`，API 返回 HTTP `422`（`UNANSWERABLE_QUESTION`）。

### 多表联合查询与关系管理
- 支持在 React 工作台或接口侧批量导入多 Sheet `.xlsx` 与原生 `.sqlite`/`.db` 文件（`POST /api/v1/datasets/import`；外部 `.sqlite` 仅作只读白名单表抽取出库并校验魔数头，隔离视图/触发器等恶意载体，导入失败整组回滚）。
- 支持同时勾选 **1 ~ 10** 张表发起跨表自然语言联查（`QueryRequestV1.datasets` 向后兼容旧版 `dataset`）；提供 `GET /api/v1/workspace/schema` 聚合展示多表字段、唯一性/全空标记与 `GET / PUT /api/v1/relations` 维护表间关联关系。

### 只读 MCP Server（接入外部 AI 助手）
安装可选依赖 `pip install -e ".[mcp]"` 后，可通过 `dataquery-mcp --db data/query.db` 或 `python -m mcp_server.server --db data/query.db` 启动服务：
- 仅暴露 `list_datasets`、`describe_dataset`、`check_answerable`、`ask_dataset` 四个纯只读工具；
- `check_answerable` 零大模型消耗快速预判缺失概念；`ask_dataset` 强制只读表白名单与 `MCP_MAX_ROWS = 100` 行数截断；
- 兼容 `mcp 2.x`（`MCPServer`）与 `mcp 1.x`（`FastMCP`），客户端 JSON 配置见 [mcp_server/README.md](mcp_server/README.md)。

### 离线评测基准（Execution Accuracy & BIRD）
```bash
# 自建 36 题（6 分类）双臂对照评测
python -m eval.run_eval --mode compare --dataset eval/datasets/orders_bench.json

# 官方 BIRD Dev 公开基准拉取与双臂对照评测（数据下载至 gitignore 的 eval/datasets/bird/）
python -m eval.seed_bird --split dev --scope full
python -m eval.run_eval --mode compare --scoring bird_ex --dataset eval/datasets/bird/bench.json --per-difficulty 10
```
详细评测指标、难度分层与单/多表分组对比说明见 [eval/README.md](eval/README.md)。

### SQL 自动重试（容错设计）
SQL 执行失败、语法护栏拦截或空结果探针命中异常过滤条件时，自动把诊断反馈回传给 LLM 让其修正 SQL，默认最多重试 2 次（API 上限 3 次）；不可回答问题与只读安全拦截会即时终止，不浪费重试次数。

### 查询缓存
相同问题不重复调用 LLM API，省成本 + 提速。缓存作用于核心库 `QueryEngine`（CLI / 直接调用场景）；
HTTP API（`/api/v1/query`）与 MCP 工具入口为避免跨请求返回陈旧结果，固定 `enable_cache=False`：响应中 `from_cache` 恒为 `false`。
```python
engine.cache_stats()   # 查看缓存统计
engine.clear_cache()   # 清空缓存
```

### 查询日志
CLI / 核心库直接调用时，每次查询自动记录到 `logs/query_log.jsonl`，包含时间、问题、SQL、结果、耗时、错误信息，可追溯。
HTTP API 与 MCP 查询路径默认关闭该逐条日志（`enable_log=False`）：用户问题与生成的 SQL 属潜在敏感业务信息，不落盘；
服务端仅保留结构化运行日志（不含问题/SQL 原文）。

### 结果清洗开关
查询结果的清洗默认开启（auto 填充缺失值 + 格式标准化），可按需关闭：
核心库 `engine.ask(question, clean_result=False)`；HTTP API 请求体传 `"clean_result": false`。

### LLM 超时
单次 LLM 调用超时默认 30 秒，环境变量 `LLM_TIMEOUT_SECONDS` 可覆盖（非法取值在构造 LLM 客户端时直接报错，见 `src/llm_client.py`）。

### 批量查询
```bash
# 创建问题文件（每行一个问题，# 开头为注释）
python -m src.cli batch questions.txt --output report.txt
```

### 单元测试
```bash
python -m pytest tests/ -v        # 后端测试（425 个用例）
cd frontend && npm test           # 前端 vitest 单测
```

### E2E 测试
Playwright 端到端测试需要真实后端与测试 API Key，一键入口会自动准备隔离库、
签发测试 Key、拉起后端与前端并运行全部用例：
```bash
bash scripts/e2e_up.sh            # Linux / macOS / Git Bash
./scripts/e2e_up.ps1              # Windows PowerShell
```

### 访问控制（API Key）
除免鉴权存活探针 `GET /api/health`（只回报进程与库文件状态，供部署平台/容器健康检查使用）外，
所有 `/api/*` 接口要求 `X-API-Key` 请求头。签发与吊销在服务器上执行：
```bash
python scripts/manage_keys.py create --name <用途> [--quota 200]  # 明文只显示一次
python scripts/manage_keys.py list
python scripts/manage_keys.py revoke <明文Key>
```
前端在左侧栏底部「访问密钥」处填入 Key（存浏览器本地）。无 Key 调接口返回 401 `AUTH_REQUIRED`，
超频/配额耗尽返回 429 `RATE_LIMITED`。限流为单进程内存实现（默认单 worker 足够）。
查询与上传均计入 Key 的当日配额（默认 200 次/天，`manage_keys.py create --quota` 可调），成功后才记账。

### 数据集与备份
- 前端左侧栏支持单选或勾选多张表联合查询，上传 CSV / Excel(.xlsx，支持多 Sheet 批量导入) / SQLite(.sqlite/.db)（≤50MB，.xls 已不再支持）后自动入库并生成画像与关联建议；
  上传计入当日配额，数据集数量上限 50 个，超出返回 429。
- 备份与恢复演练：
```bash
python scripts/backup_db.py --db data/query.db --dir backups --keep 7
cp backups/query_<timestamp>.db /tmp/restored.db
python -c "import sqlite3; print(sqlite3.connect('/tmp/restored.db').execute('SELECT COUNT(*) FROM orders').fetchone())"
```

### CI 检查

GitHub Actions 会执行全量后端测试（`pytest tests/ -q`，425 个用例）、前端 vitest 单测、Playwright e2e 真实链路（经 `scripts/e2e_up.sh` 自动签发测试 Key）、依赖安全审计（pip-audit / npm audit）、非阻塞 ruff lint 与 mypy 类型检查、React 生产构建与密钥清扫，配置文件为 `.github/workflows/ci.yml`。
依赖更新由 [Dependabot](.github/dependabot.yml) 管理（pip / npm / GitHub Actions，周更）。
