# DataQuery-Copilot 优化说明书与技术方案

> **状态**：方案评审中
> **适用范围**：`DataQuery-Copilot` 核心引擎（`src/`）、HTTP 服务层（`api/`）、离线评测体系（`eval/`）及可选协议扩展（`mcp_server/`）
> **对标参考**：[`NVIDIA/auto-ontology`](https://github.com/NVIDIA/auto-ontology)、[`NVIDIA/auto-ontology-eval`](https://github.com/NVIDIA/auto-ontology-eval)

---

## 1. 背景与优化目标

### 1.1 现状诊断

`DataQuery-Copilot` 目前已打通「自然语言 → SQL 生成 → 安全校验 → SQLite 执行 → 数据清洗 → 图表输出」的完整闭环，并完成了较扎实的工程化基座建设：
- HTTP 服务层具备 `/api/v1/*` 统一响应信封、API Key 鉴权/配额/限流（`api/auth.py`）、多数据集上传与白名单隔离（`api/datasets.py`）、结构化 JSON 日志与指标统计；
- 执行层已落地 SQLite `set_authorizer` 表白名单、`set_progress_handler` 超时中断以及 `fetchmany` 行数截断（`src/data_loader.py`）；
- 测试体系具备 252 个后端单测、前端 Vitest 单测与 Playwright E2E 链路。

但对照 `NVIDIA/auto-ontology` 与 `NVIDIA/auto-ontology-eval` 的架构拆解，并逐行审计当前源码后，可以明确发现**核心 Text-to-SQL 智能化能力与准确率保障仍停留在第一代"裸 Schema 直出 + 异常触发重试"阶段**，主要存在 7 类结构性短板：

1. **Schema 语义贫困与入库路径分裂**：`DataLoader.get_schema_text()` 只给 LLM 提供列名和 SQLite 粗粒度类型，缺少低基数枚举值、数值范围、日期格式和全空列提示；同时 Web 上传 `register_upload()` 绕过了 `_optimize_dtypes()`，导致 Web 端日期/数值列全成 `TEXT`。
2. **SQL 静态校验与纠错能力有限**：`LLMClient.validate_sql()` 依赖正则黑名单剥离注释和关键字，无法感知完整语法树；列名/表名拼错必须等 SQLite 执行报错才能触发重试，且报错信息不附带相近真实列名建议。
3. **对"假空结果"完全失明**：`QueryEngine.ask()` 仅在 `execute_query()` 抛出异常时才调用 `fix_sql()`。一旦生成语法合法但 `WHERE` 字面量与库内存储不一致（如中文与英文枚举混用、全简称偏差、数字类型引号错配）的查询，SQLite 静默返回 0 行（或 `COUNT(*)=0` / `SUM=NULL`），系统直接将其当作正确结果返回。
4. **Prompt 硬编码示例诱导幻觉且缺乏业务口径**：`_build_system_prompt()` 中硬编码了 `orders / category / amount` 示例，面对用户上传的自定义数据集反而容易诱导模型写错表名或列名；同时缺乏"复购率""有效订单"等业务口径定义（Glossary）及缺失维度拒答边界。
5. **时间趋势图识别失效**：`Visualizer.detect_chart_type()` 第 82 行仅凭 `is_datetime64_any_dtype()` 判断折线图，但 SQLite 的 `strftime()` / `date()` 返回值为 `TEXT`（pandas `object` dtype），导致几乎所有按日/月趋势查询全部退化为柱状图；多列纯文本结果也有误判为 `bar` 的逻辑漏洞。
6. **缺乏离线准确率回归基准**：现有 252 个单测主要验证代码逻辑与 Mock 行为，缺少端到端 Text-to-SQL 执行准确率（Execution Accuracy）的客观量化基准，调优 Prompt 或更换模型缺少数据依据。
7. **外部 Agent 生态接入空白**：目前仅支持 CLI 与自有 Web 工作台，尚未暴露只读 MCP（Model Context Protocol）工具，无法被 Cursor、Claude Desktop 或其他 Agent 编排器直接调用。

### 1.2 核心设计原则

1. **下沉确定性护栏，保持 Prompt 克制**：借鉴 `NVIDIA/auto-ontology`（`react/prompts.py` 与 `react/run_sql.py`、`empty_result.py`）实测验证的工程哲学——不在 Prompt 里堆砌冗长 SQL 规则，而是把安全校验、Schema 幻觉拦截、拼写纠错、空结果滤条件探针等职责交给基于 `sqlglot` AST 与轻量 SQL 探查的确定性代码。
2. **坚守轻量零外部基础设施定位**：不引入 `auto-ontology` 的 PostgreSQL + pgvector + Redis 重栈；所有 Profiling 缓存、数据集 Glossary 与评测基准全部立足现有 SQLite 与纯 Python 库，保持个人开发者与小团队"一条命令启动"的体验。
3. **契约兼容与灰度可回滚**：严格保持 `/api/v1/*` 现有响应结构向后兼容（仅做向后兼容的可选字段扩展或内部增强）；所有核心优化项均提供独立的开关参数或环境变量，支持逐项灰度开启与一键回滚。

---

## 2. 优化全景总览表

| 编号 | 优化模块 | 针对代码部分 | 优先级 | 核心痛点 | 关键技术手段 | 预期核心收益 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **OPT-01** | Schema 富上下文 Profiling 与入库统一 | `src/data_loader.py`、`api/datasets.py` | **P0** | 无枚举/日期格式/空列信息；Web 上传跳过类型推断 | 表级轻量采样 Profiling + `profile_json` 持久化 + 统一 `_optimize_dtypes` | 枚举/日期错配失败下降 60%–80%，单轮一次命中率明显提升 |
| **OPT-02** | `sqlglot` AST 安全校验与执行前幻觉纠错 | `src/llm_client.py`、`src/query_engine.py`、新增 `src/sql_guard.py` | **P0** | 正则校验存在盲区；列名拼错需等 DB 报错且无纠错建议 | `sqlglot` AST 只读树校验 + 表/列存在性检查 + `difflib` 拼写建议 | 消除正则边界盲区；列名拼写类错误首轮修正率 >= 95% |
| **OPT-03** | 空结果过滤条件自动探针 | `src/query_engine.py`、新增 `src/empty_probe.py` | **P0** | `WHERE` 字面量偏差导致 0 行或 `0/NULL` 时静默放行 | 捕获 0 行/空聚合结果，拆解 `WHERE/HAVING` 谓词探测真实枚举/极值并回传修正 | 中文/枚举偏差导致的"假空结果"减少 50%–70% |
| **OPT-04** | Prompt 精简与数据集级业务口径 Glossary | `src/llm_client.py`、`api/datasets.py`、`api/main.py`、`api/models.py` | **P1** | 硬编码 `orders` 示例误导自定义表；业务口径口径不一 | 移除硬编码示例 + 增补形状/不可回答规则 + `dataset_glossary` 表与接口 | 跨自定义数据集列幻觉大幅下降；口径一致性接近 100% |
| **OPT-05** | 图表类型识别修复与趋势图增强 | `src/visualizer.py` | **P1** | SQLite 日期函数返回 `TEXT` 导致折线图全变柱状图；纯文本多列误判 `bar` | `_is_temporal_series` 正则/格式识别 + 数值列存在性门禁 + 稀疏刻度 | 时间趋势查询 `chart_hint="line"` 命中率从近 0% 提升至 >90% |
| **OPT-06** | Execution Accuracy 离线回归评测基准 | 新增 `eval/` 目录（数据集 + 运行脚本） | **P1** | 改动 Prompt/策略缺乏客观准确率指标 | 30–50 题分级数据集 + 确定性结果集比对（参考 `auto-ontology-eval`） | 建立可量化基线，输出准确率/假空率/重试率/延迟对比 |
| **OPT-07** | 只读 MCP Server 能力开放 | 新增 `mcp_server/server.py`、`pyproject.toml` | **P2** | 无法接入 Cursor / Claude Desktop 等外部 Agent | 基于 FastMCP 暴露 4 个只读工具，复用底层白名单与超时保护 | 具备标准 MCP 生态接入能力，提升产品延展性 |

---

## 3. 逐项优化说明书与技术方案

### OPT-01（P0）：Schema 富上下文 Profiling 与入库路径统一

#### 1. 优化针对的部分
- `src/data_loader.py`：`get_schema_text`（L197–214）、`_optimize_dtypes`（L139–164）、`load_csv`（L74–102）、`load_excel`（L104–137）。
- `api/datasets.py`：`init_dataset_tables`（L29–39）、`register_upload`（L88–142）。

#### 2. 优化理由说明
1. **Prompt 缺乏值分布导致高频低级错误**：当前 `get_schema_text()` 仅输出 `表名` 与 `列名 (类型)`。例如当数据库 `orders.category` 实际存储为英文 `"Electronics"` 或缩写 `"3C"`，或 `order_date` 存为 `"2025/01/15"` 时，LLM 只能凭经验猜测 `"电子产品"` 或 `"%Y-%m-%d"`，极易写出查无结果的 SQL。
2. **CLI 与 Web 上传入库行为不一致**：`DataLoader.load_csv()` / `load_excel()` 会调用 `_optimize_dtypes()` 将可解析的字符串列转为日期和数值；但 `api/datasets.py` 的 `register_upload()`（L113–126）读取 DataFrame 后直接调用 `df.to_sql()`，跳过了 `_optimize_dtypes()`，导致通过前端上传的数据集日期和数字列大量退化为 `TEXT`，影响排序、范围过滤和类型推断。
3. **缺少表结构元数据支撑后续高级护栏**：`NVIDIA/auto-ontology` 在 Per-table pass 中会采集样本值、低基数枚举、全空列、唯一率 `distinct_ratio` 与日期格式，这既是 Prompt 上下文，也是后续做空结果比对与多表 JOIN 扇出分析的基础。

#### 3. 技术方案
- **统一入库类型优化**：
  - 将 `DataLoader._optimize_dtypes()` 提升为可复用的静态/模块方法 `optimize_dataframe_dtypes(df)`，在 `api/datasets.py` 的 `register_upload()` 写入 SQLite 前显式调用，消除 CLI 与 Web 端入库差异。
  - 注意对纯数字编码列（如带前导零的邮编/订单号字符串 `"00123"`）增加保护：若转数值后丢失前导零或与原始非空字符串长度分布冲突，保持 `TEXT`。
- **新增轻量 Profiling 能力（`DataLoader.profile_table`）**：
  - 采样边界：使用 `SELECT * FROM <table> LIMIT 1000` 采样（可配置 `sample_rows=1000`），并额外执行一次 `SELECT COUNT(*) FROM <table>` 获取准确总行数。
  - 逐列统计以下字段并生成结构化字典：
    - `null_ratio` / `is_all_null`：若采样全为 NULL，补一次全表非空检测 `SELECT 1 FROM <table> WHERE col IS NOT NULL LIMIT 1`，确认全表无值时标记 `[ALL_NULL]`，防止模型选该列做过滤或聚合；
    - `distinct_count` 与 `distinct_ratio`（`nunique / non_null_count`）：若 `distinct_ratio >= 0.95` 标记为高唯一候选键（为未来多表 JOIN 扇出校验预留）；
    - **低基数枚举值**：对于非高唯一且单值平均长度 `<= 40` 字符的文本列，若不同值个数 `<= 20`，提取前 10 个高频样本值（每个值截断至 40 字符）；
    - **数值/日期特征**：数值列记录 `min` / `max`；日期列或符合日期正则的文本列记录 1–2 个真实存储格式样例（如 `sample_format: "2025-01-15 00:00:00"`）。
- **Schema 文本渲染与元数据持久化**：
  - `DataLoader.get_schema_text(table_name, include_profile=True, profile=None)` 保留原有结构骨架，在每列后按需追加精简摘要，例如：
    ```text
    表名: orders (总行数: 5000)
    列:
      - order_id (INTEGER) [unique]
      - order_date (TEXT) [date_sample: "2025-01-15 00:00:00"]
      - category (TEXT) [values: "电子产品", "服装", "家居", "食品"]
      - amount (REAL) [range: 12.5 .. 9800.0]
      - remark (TEXT) [ALL_NULL]
    ```
  - 在 `api/datasets.py` 的 `datasets` 表通过幂等迁移（`PRAGMA table_info(datasets)` 检测缺失列后执行 `ALTER TABLE datasets ADD COLUMN profile_json TEXT`）缓存 Profiling JSON：上传入库时生成一次并落库，后续 `/api/v1/query` 直接读取缓存拼装 Prompt，查询路径零额外扫描开销；对历史默认表 `orders`，首次查询时懒计算并可写入内存或表级缓存。
  - 增加环境变量 `DQC_SCHEMA_PROFILE_ENABLED`（默认 `1`），关闭时退回纯列名模式。

#### 4. 预期优化效果
- **定性效果**：模型在生成第一条 SQL 前即可获知真实枚举值、日期写法、数值量级和空列情况，Web 上传与 CLI 数据行为完全一致。
- **量化目标**：
  - 因枚举值/日期格式/空列导致的首次查询失败率或 0 行率下降 **60%–80%**；
  - 单次查询的 `fix_sql` 平均触发次数下降 **>= 30%**；
  - Schema 文本控制在单表约 300–600 tokens 以内（截断上限保护），总推理耗时因重试减少而净下降。

#### 5. 风险与边界控制
- **宽表 Token 膨胀**：单表超过 40 列或长文本列（如商品详情、JSON 串）可能撑大 Prompt。规避策略：单个样本值硬截断 40 字符、单列最多展示 8 个枚举值、单列平均字符长度 > 60 跳过枚举展示，表超 40 列时自动收紧样本展示。
- **全表大文本扫描耗时**：全部基于 `LIMIT 1000` 采样 + `COUNT(*)`，全表检查仅针对采样全 NULL 列且用 `LIMIT 1` 短路，50MB 级别 SQLite 单表 Profiling 控制在 **500ms** 以内。

---

### OPT-02（P0）：基于 `sqlglot` 的 AST 只读安全校验 + 执行前表/列幻觉纠错

#### 1. 优化针对的部分
- `src/llm_client.py`：`validate_sql`（L189–227）、`fix_sql`（L229–301）。
- `src/query_engine.py`：`ask` 中的校验与重试入口（L136–204）。
- 新增模块：`src/sql_guard.py`；依赖文件：`pyproject.toml`、`requirements.txt`。

#### 2. 优化理由说明
1. **正则安全校验的结构性局限**：当前 `validate_sql()` 用正则剔除单双引号和注释后匹配 `\bINSERT\b` 等关键字。正则无法理解 SQL 语法树结构，在遇到深层嵌套、特殊方言语法或复杂 CTE 时天然脆弱；同时只检查“禁止关键词”，无法精准提取查询实际引用的表名和列名。
2. **幻觉报错链路长且缺少提示**：当 LLM 幻觉出不存在的列名（如把 `total_amount` 写成 `amount_total`）或引用多语句/错误方言时，当前必须等 SQLite 执行报错 `no such column: amount_total`，不仅增加无效 DB 往返，而且 SQLite 错误信息不会给出候选真实列名，模型有时会连续两次猜错同一个字段。
3. **对标依据**：`NVIDIA/auto-ontology` 的 `react/run_sql.py` 通过 `sqlglot` AST 遍历检查实现只读安全检查、非存在表/列拦截与 `difflib.get_close_matches` 相近列名推荐，实测在不调用额外 LLM 的前提下大幅提高了首轮纠错命中率。

#### 3. 技术方案
- **引入依赖**：在 `pyproject.toml` 与 `requirements.txt` 增加纯 Python 零二进制编译依赖 `sqlglot>=25.0.0`。
- **新建 `src/sql_guard.py`**，提供两道确定性检查（不触发数据库查询）：
  1. **`check_read_query(sql: str) -> GuardResult`（AST 级只读安全检查）**：
     - 使用 `sqlglot.parse(sql, read="sqlite")` 解析；解析失败则返回语法错误摘要。
     - 严格要求解析后有效语句数 `len(statements) == 1`，且根节点为 `exp.Query`（涵盖 `SELECT` 与 `WITH ... SELECT`）。
     - 递归遍历 AST 全树（`statement.walk()`），拒绝任意位置出现的写/DDL/锁/命令节点：`exp.Insert`, `exp.Update`, `exp.Delete`, `exp.Merge`, `exp.Create`, `exp.Drop`, `exp.Alter`, `exp.Command`, `exp.Into`, `exp.Lock`, `exp.Pragma`，以及危险系统扩展函数（如 `load_extension`）。
     - 与 `DataLoader.execute_query()` 现有的 SQLite `set_authorizer` 构成“**编译期 AST + 运行期 Authorizer**”双层纵深防御。
  2. **`check_schema_names(statement: exp.Expression, table_columns: dict[str, list[str]]) -> list[str]`（执行前表/列幻觉检查）**：
     - 收集派生表名（`exp.CTE` 别名、`exp.Subquery` 别名）与输出列别名（`exp.Alias`），避免将合法的临时别名误报为幻觉。
     - 检查所有物理 `exp.Table` 是否在允许白名单内（允许 `sqlite_master` 等只读元表或仅允许目标表，保持与 `allowed_tables` 一致），若未知则附加 `did you mean` 推荐。
     - 检查限定列（`alias.col`）与非限定列（无 CTE/子查询歧义时）是否存在于对应真实表的列清单中；不存在时调用 `difflib.get_close_matches(col, valid_cols, n=3, cutoff=0.5)` 生成明确纠错消息，例如：
       `Unknown column: o.total_amt (did you mean: amount, total_price?)`
- **集成到 `LLMClient` 与 `QueryEngine`**：
  - `LLMClient.validate_sql()` 内部委托 `sql_guard.check_read_query()`，保持对外返回 `bool` 签名不变（兼容所有既有单测）。
  - 在 `QueryEngine.ask()` 中：只读安全失败仍返回 `SQL_REJECTED`（422）；若只读通过但 `check_schema_names()` 发现未知表/列，则**不执行 SQLite**，直接将拼写纠错信息记入 `failure_history` 并消耗重试次数调用 `llm.fix_sql()` 自动修正。
  - 增加降级开关 `DQC_SQLGLOT_GUARD_ENABLED`（默认 `1`）。

#### 4. 预期优化效果
- **定性效果**：彻底摆脱正则黑名单在复杂 SQL 上的脆弱性；模型在遭遇字段名拼错时能直接看到真实候选列名。
- **量化目标**：
  - AST 只读安全检查对多语句、嵌套写操作、危险系统扩展调用的拦截率达到 **100%**；
  - 字段名拼写/轻微幻觉类错误在单次 `fix_sql()` 后的修复成功率达到 **>= 95%**；
  - 对既有 252 个单测保持 100% 兼容。

#### 5. 风险与边界控制
- **SQLite 方言与 `sqlglot` 误报风险**：若查询包含多层复杂 CTE、`SELECT` 别名在 `ORDER BY`/`HAVING` 中的特殊引用，非限定列检查可能出现误报。规避策略：**严格遵循 `auto-ontology` 的保守原则**——只要当前查询存在 CTE 或子查询且列未加表限定符，则跳过该非限定列的未知检查，宁可放行给 SQLite 真实执行判定，绝不误杀合法复杂 SQL。

---

### OPT-03（P0）：空结果过滤条件自动探针（Empty-Result Filter Probing）

#### 1. 优化针对的部分
- `src/query_engine.py`：`ask` 方法的执行与重试循环（L155–204）。
- 新增模块：`src/empty_probe.py`。

#### 2. 优化理由说明
1. **静默假空结果是 Text-to-SQL 最隐蔽的杀手**：用户问“上个月电子产品的销售额”或“华东区的订单量”，LLM 若在 `WHERE` 写了 `category = '电子'`（库内是 `'电子产品'`）或 `region = '华东区'`（库内是 `'华东'`），甚至在整型列写 `status = '1'`，SQLite 不会报任何错，只会安静地返回 0 行；若查询是 `SELECT SUM(amount) FROM orders WHERE ...`，SQLite 会返回 1 行 `[None]`，若是 `COUNT(*)` 则返回 1 行 `[0]`。
2. **现状无任何防御手段**：当前 `QueryEngine.ask()` 第 160 行只要 `execute_query()` 不抛异常就直接 `break` 结束，用户拿到 0 或空表后往往误以为业务上真的没有这笔数据。
3. **对标依据**：`NVIDIA/auto-ontology` 的 `react/empty_result.py` 专门针对“带过滤条件返回 0 行”和“无 `GROUP BY` 的纯聚合返回 `0/NULL`”拆出单列谓词做轻量数据探查，是其在复杂真实库上拉开准确率的关键机制之一。

#### 3. 技术方案
- **新建 `src/empty_probe.py`**，核心流程如下：
  1. **触发判定（`should_probe_empty_result(statement, df)`）**：
     - 情况 A：`len(df) == 0`，且 AST 中存在 `WHERE` 或 `HAVING` 子句；
     - 情况 B：`len(df) == 1` 且无 `GROUP BY`，所有输出列均为聚合函数（`COUNT` / `SUM` / `AVG` / `MIN` / `MAX`），且每个单元格的值要么为 `None`（`NaN`），要么是裸 `COUNT(...)` 返回的 `0`（注：非 `COUNT` 聚合算出 `0` 可能是真实数值之和，不触发），且 AST 存在 `WHERE`/`HAVING`。
     - 约束：每次 `ask()` **最多触发 1 次**探针（通过 `empty_probed: bool` 标记控制），且仅当当前仍有剩余重试额度（`attempt < max_retries`）及 `enable_empty_probe=True` 时执行，不额外突破用户设定的 `max_retries` 上限。
  2. **谓词拆解（`extract_filter_predicates(statement, max_filters=4)`）**：
     - 用 `sqlglot` 提取 `WHERE` / `HAVING` 中“单列与字面量比较”的简单谓词（支持 `=`, `IN`, `LIKE`, `>`, `>=`, `<`, `<=`, `BETWEEN`），排除嵌套子查询或窗口函数，最多取前 4 个谓词。
  3. **独立安全探查（`probe_filters(loader, table_name, predicates)`）**：
     - 全程复用 `DataLoader.execute_query(..., allowed_tables=(table_name,), max_rows=20)`，严格受表白名单与 `query_timeout` 保护。
     - 对每个提取出的过滤条件，生成单列独立探测语句：`SELECT 1 FROM <table> WHERE <predicate> LIMIT 1`。
     - 若某条件**单独匹配为 0 行**，立即追加探查该列的真实存储形态：
       - 若为等值/模糊字符串比较：先查大小写忽略/包含匹配（`WHERE LOWER(col) LIKE '%kw%' LIMIT 10`），未命中再取 `SELECT DISTINCT col FROM <table> WHERE col IS NOT NULL LIMIT 10`；
       - 若为范围比较：查询 `SELECT MIN(col) AS min_v, MAX(col) AS max_v FROM <table>`。
  4. **诊断注入与收敛防死循环**：
     - 将“哪几个过滤条件单独匹配 0 行 + 该列实际存储的样本值/范围”拼成结构化诊断信息，作为一次虚拟失败喂给 `llm.fix_sql()`。
     - **收敛保障**：若模型修正后生成的 SQL 与探查前 SQL 语义文本完全一致（说明模型确认就是查这个值、数据里确实没有），或修正后依然为空，直接放行返回结果，绝不反复重试。

#### 4. 预期优化效果
- **定性效果**：用户用简称、别名、大小写偏差或日期格式偏差提问时，系统能自动识别真实库内枚举并完成自愈，避免返回误导性的“0 行 / 0 元”。
- **量化目标**：
  - 过滤条件字面量不匹配引起的"假空结果"率降低 **50%–70%**；
  - 正常“本来就无数据”的查询最多增加 1 次轻量探针 + 1 次 `fix_sql`（仅当含过滤条件且首次为 0 行时触发），非空结果的查询 **零额外延迟**。

#### 5. 风险与边界控制
- **延迟与 API 成本控制**：探针本身仅在 `len(df) == 0` 或纯聚合全 `0/NULL` 时触发，且单次最多提取 4 个谓词；每次 `ask()` 硬限制最多探查 1 次，且不突破 `max_retries`（API 层 `QueryRequestV1.max_retries` 默认 2、上限 3）。
- **与 `clean_result` 顺序协调**：空结果判定必须在 `DataCleaner` 填充缺失值之前执行（即拿到原始 SQLite `df` 时立即判断），防止清洗改变 `None` 状态。
- **开关控制**：支持 `QueryEngine(..., enable_empty_probe: bool = True)` 参数与环境变量 `DQC_EMPTY_PROBE_ENABLED`（默认 `1`），测试或低成本场景可显式关闭。

---

### OPT-04（P1）：Prompt 精简重构与数据集级轻量语义口径（Glossary）

#### 1. 优化针对的部分
- `src/llm_client.py`：`_build_system_prompt`（L112–145）、`generate_sql`（L79–110）、`fix_sql`（L229–301）。
- `api/datasets.py`、`api/main.py`、`api/models.py`、`api/services.py`。

#### 2. 优化理由说明
1. **硬编码示例引发跨表污染**：`src/llm_client.py` L136–144 固定写了 `SELECT category, SUM(amount) as total_sales FROM orders GROUP BY category`。当用户在 Web 端上传了一个叫 `ds_hr_salaries_a1b2c3` 的表并提问时，示例里的 `orders`、`category`、`amount` 反而会干扰模型注意力或诱发幻觉。
2. **业务指标口径缺失**：例如用户问“复购率排名前 10 的商品”或“本月有效 GMV”，不同团队对“复购”“有效订单（排除退款/取消）”定义不同。目前无处配置，模型每次全靠猜。
3. **缺少输出列形状约束与不可回答边界**：当前未约束“不要多余返回未问到的 ID/明细列”，也未定义当提问涉及表里根本没有的维度（如对只有订单金额的表问“广告 ROI”）时如何礼貌拒绝，导致模型硬拼出错 SQL。

#### 3. 技术方案
- **Prompt 重构（对标 `auto-ontology` `prompts.py`）**：
  - **移除硬编码 `orders` 示例**，将 System Prompt 精简为 4 条高信噪比核心规则：
    1. 只生成单条 SQLite 只读 `SELECT` / `WITH ... SELECT` 语句，使用 `strftime()` / `date()` 处理日期；
    2. 严格只使用 Schema 中真实存在的表名和列名；
    3. **输出形状约束**：只 `SELECT` 问题明确要求的字段，按提问提到的顺序从左到右输出；未要求汇总、分组或 Top-N 时不要擅自添加 `GROUP BY` 或 `LIMIT`；
    4. **口径优先与不可回答边界**：若下方提供 `GLOSSARY` 业务口径定义，必须严格按其计算；若问题需要的核心业务实体或度量在表结构与术语表中**完全缺失**（如问表里不存在的业务维度），禁止编造列名，直接返回单行约定拒绝标记（例如 `-- UNANSWERABLE: 缺失字段说明`）。
  - 在 `QueryEngine` 层识别 `-- UNANSWERABLE:` 响应，映射为结构化错误码 `UNANSWERABLE_QUESTION`（或保持兼容返回可读原因），不消耗无效重试。
- **数据集级轻量语义口径（`dataset_glossary`）**：
  - 在 SQLite 新增元信息表：
    ```sql
    CREATE TABLE IF NOT EXISTS dataset_glossary (
        id TEXT PRIMARY KEY,
        dataset_id TEXT NOT NULL,   -- 'orders' 表示默认表，或 datasets.id
        term TEXT NOT NULL,         -- 业务术语/指标名，如 "有效订单"、"复购率"
        definition TEXT NOT NULL,   -- 业务解释，如 "状态为已完成且金额大于0的订单"
        sql_expr TEXT DEFAULT '',   -- 可选标准 SQL 片段，如 "status = 'completed' AND amount > 0"
        updated_at TEXT NOT NULL
    );
    ```
  - 后端提供轻量 API（`GET/PUT /api/v1/datasets/{dataset_id}/glossary` 或 CLI 管理命令），复用现有 `require_api_key` 鉴权。
  - 查询时按 `dataset_id` 读取对应术语列表，仅当非空时在 System Prompt 中动态拼入 `GLOSSARY` 区块（参考 `auto-ontology` 的 `custom_prompts_section()`），无配置时不占用任何 token。

#### 4. 预期优化效果
- **定性效果**：自定义上传数据集不再受 `orders` 样本示例干扰；企业或个人常用业务指标口径实现可沉淀、可复用；面对表里确实没有的数据能做到"知之为不知"。
- **量化目标**：
  - 业务指标/自定义口径类问题的 SQL 口径一致率接近 **100%**；
  - 跨自定义数据集的表/列幻觉率进一步下降；
  - 针对"表外维度"提问的胡编 SQL 率下降 **>= 80%**。

#### 5. 风险与边界控制
- **不可回答误拒风险**：模型有时会过于保守而拒答。控制方法：在 Prompt 明确要求仅当核心实体/度量在 Schema 中“彻底找不到任何可映射列”时才输出 `UNANSWERABLE`；且在 CLI/API 返回清晰提示引导用户核对字段。
- **Glossary 过长**：单数据集限制最多配置 30 条术语，每条 `definition + sql_expr` 限制在 300 字符内，防止挤占上下文。

---

### OPT-05（P1）：可视化图表类型识别修复与趋势图增强

#### 1. 优化针对的部分
- `src/visualizer.py`：`detect_chart_type`（L72–103）、`line_chart`（L132–150）。

#### 2. 优化理由说明
1. **日期趋势图普遍失效（真实代码 Bug）**：`detect_chart_type()` 第 82 行仅判断 `pd.api.types.is_datetime64_any_dtype(df[col1])`。但 SQLite 没有原生 `DATE/DATETIME` 列类型，且 LLM 遵循 Prompt 使用 `strftime('%Y-%m', order_date)` 或 `date(order_date)` 后，返回给 `DataLoader.execute_query()` 的第一列是纯字符串（pandas `object` dtype）。这导致前端展示和本地绘图时，**几乎所有按日/月/年统计的趋势查询全部被判为 `"bar"` 而非 `"line"`**。
2. **多列纯文本明细误判为柱状图**：`detect_chart_type()` 第 100 行写的是 `if num_cols > 2 and not cls._is_numeric(df.iloc[:, 0]): return "bar"`，未检查第 2 列起是否真的包含数值列。若查询返回 3 列纯文本（如 `order_id` 被存成文本 + `customer` + `city`），会被误判为 `bar` 并在 `bar_chart()` 中产生异常或空图。
3. **长序列 X 轴标签重叠**：`line_chart()` 当日期点数超过 15 个时横轴文字直接密集挤压。

#### 3. 技术方案
- **新增时间序列字符串识别器 `_is_temporal_series(series: pd.Series) -> bool`**：
  - 若已是 `datetime64` 直接返回 `True`；
  - 若为字符串/object 列，去除空值后（非空唯一值 `>= 2`），校验是否全部匹配常见标准时间格式正则：
    - `^\d{4}-\d{2}$`（年月 `2025-03`）
    - `^\d{4}-\d{2}-\d{2}$`（年月日 `2025-03-15`）
    - `^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$`（时间戳）
    - `^\d{4}/Q[1-4]$` 或 `^\d{4}-W\d{2}$`（季度/周）
  - 当两列满足“第 1 列 `_is_temporal_series` 且第 2 列数值”时，优先返回 `"line"`；多列（`num_cols > 2`）满足“第 1 列 `_is_temporal_series` 且后续至少有 1 个数值列”同样支持返回 `"line"`（多折线对比）。
- **修复多列 `bar` 误判**：
  - `num_cols > 2` 时必须校验 `any(cls._is_numeric(df[c]) for c in df.columns[1:])` 且行数 `<= 30`，否则稳妥降级为 `"table"`。
- **增强 `line_chart` 可读性**：
  - 当数据点 `> 12` 时，按步长抽样设置 `xticks` 刻度标签，避免日期文字重叠。

#### 4. 预期优化效果
- **定性效果**：所有“按月销售额趋势”“近 30 天每日订单量”查询在前端 `chart_hint` 和本地输出图上均能正确渲染为折线图；纯文本宽表正确渲染为表格。
- **量化目标**：
  - SQLite 日期聚合查询的 `chart_hint="line"` 识别准确率从接近 **0%** 提升至 **> 90%**；
  - 多列无数值列被误判为 `bar` 的缺陷降至 **0%**。

#### 5. 风险与边界控制
- **普通数字列误判时间**：因为只匹配带分隔符的标准日期格式（`YYYY-MM`、`YYYY-MM-DD` 等），不匹配纯 4 位整数（如普通编号或数量），避免把普通整型 ID 误判为时间序列。

---

### OPT-06（P1）：Text-to-SQL Execution Accuracy 离线回归评测基准

#### 1. 优化针对的部分
- 新增 `eval/` 目录：`eval/README.md`、`eval/datasets/orders_bench.json`、`eval/run_eval.py`。

#### 2. 优化理由说明
1. **缺少端到端真实准确率度量**：现有 252 个单测验证的是工程边界、鉴权和 Mock 逻辑，无法回答“升级 Prompt 或增加空结果探针后，真实 LLM 在真实 SQLite 上的 SQL 准确率到底提高了多少个百分点”。
2. **对标依据**：`NVIDIA/auto-ontology-eval` 的核心价值在于**双臂对照 + 确定性执行结果集比对（Execution Accuracy）**——用同一组问题、同一个模型，对比优化前（Control）与优化后（Treatment）的真实运行结果，精确打印“修了哪些题、退化了哪些题”，避免凭感觉改 Prompt。

#### 3. 技术方案
- **构建分级离线评测集（`eval/datasets/orders_bench.json`）**：
  - 初期覆盖 30–50 道与业务强相关的测试题（基于 `scripts/generate_sample_data.py` 生成的确定性数据集及一个模拟脏枚举自定义表），按 6 个维度分级标注：
    1. 基础聚合与排序（Top-N / Group By）
    2. 多条件时间与数值范围过滤
    3. 日期趋势统计（同步验证 `chart_hint == "line"`）
    4. **易错枚举/别名偏差**（专测 OPT-01 与 OPT-03 收益）
    5. **业务口径指标**（专测 OPT-04 Glossary 收益）
    6. **表外不可回答问题**（专测防胡编能力）
- **实现确定性评测器（`eval/run_eval.py`）**：
  - 对每道题执行 Gold SQL 与模型生成的 SQL（同库只读执行），采用与 BIRD / `auto-ontology-eval` 一致的确定性比对逻辑：
    - 忽略列别名差异，聚焦结果矩阵；
    - 浮点数允许微小容差（如 `abs(a - b) <= 1e-4`）；
    - 当题目标记为顺序无关（无 `ORDER BY` 要求）时，对行做多重集（multiset）规范化比对；
    - 统计并输出：总 Execution Accuracy（%）、分类别准确率、假空结果率（%）、平均重试次数、P50/P95 延迟（s）、及前后版本题级 Flip 报告（`fixed` vs `regressed`）。
  - 支持 `--baseline`（关闭 OPT-01~04 新特性）与 `--enhanced`（全开）一键双臂对比，作为人工/发版前门禁（因调用真实 LLM API，不放进无 Key 的默认 CI，可在本地或手动触发工作流中运行）。

#### 4. 预期优化效果
- **定性效果**：把"感觉变好了"变成可量化、可复现的工程指标；每次改动 Prompt、切换模型（如 DeepSeek 不同版本）都能先跑评测再上线。
- **量化目标**：建立 `v1` 基线并记录基线报告；预期全套 P0+P1 优化落地后，综合 Execution Accuracy 提升 **>= 15 个百分点**，枚举偏差类题目准确率提升 **>= 40 个百分点**。

#### 5. 风险与边界控制
- **LLM 波动性**：评测脚本记录模型名、温度和固定随机种子（支持 `--runs 3` 取均值/pass@1），并把完整评测轨迹导出到 `eval/reports/` 供排查具体错题。

---

### OPT-07（P2，可选扩展）：只读 MCP Server 能力开放

#### 1. 优化针对的部分
- 新增 `mcp_server/` 目录：`mcp_server/__init__.py`、`mcp_server/server.py`、`mcp_server/README.md`。
- `pyproject.toml`：新增 `[project.optional-dependencies]` 的 `mcp` 分组（如 `mcp>=1.0.0`），不污染基础运行依赖。

#### 2. 优化理由说明
1. **生态能力扩展**：在当前的 AI 开发与办公场景中，用户经常希望在 Cursor、Claude Desktop 或本地 Agent 中直接用自然语言查本地 CSV/SQLite 数据。
2. **对标依据**：`NVIDIA/auto-ontology` 的 `mcp/` 模块通过 FastMCP 暴露了只读工具集，使其核心能力既能服务 Web UI，也能无缝融入外部 AI 编程/工作流。

#### 3. 技术方案
- 基于 FastMCP 封装 4 个**严格只读**的 MCP 工具（通过 `stdio` 或本地 `SSE/Streamable HTTP` 运行）：
  1. `list_datasets()`：列出当前 SQLite 中的默认表与已注册数据集元信息；
  2. `describe_dataset(dataset_id)`：返回表结构、Profiling 摘要（OPT-01）与 Glossary 口径（OPT-04）；
  3. `check_answerable(dataset_id, question)`：快速判断数据集字段与 Glossary 是否覆盖问题涉及的实体/维度（轻量提示是否缺失字段）；
  4. `ask_dataset(dataset_id, question, clean_result=True)`：直接调用 `QueryEngine.ask()` 返回 SQL、结构化行数据（上限 100 行）、`chart_hint` 与执行耗时。
- 复用 `DataLoader` 的 `set_authorizer` 表白名单和 `query_timeout` 防护，严禁暴露写库、删表、管理 Key 等任何高危操作。

#### 4. 预期优化效果
- **定性效果**：将 `DataQuery-Copilot` 从"独立网页/命令行工具"升级为"可被主流 AI 客户端直接挂载的本地数据查询服务端"，极大提升作品集或团队内部的工具复用价值。

#### 5. 风险与边界控制
- **本地权限与数据安全**：默认仅监听本地 stdio，不默认开放公网端口；单次返回行数受 `V1_MAX_ROWS=100` 截断限制，防止超大结果塞爆客户端 Agent 上下文。

---

## 4. 升级后整体架构图

```mermaid
flowchart TD
    U["用户入口: CLI / React Web / REST API v1 / MCP 客户端"] --> IN{"请求类型"}

    IN -- "上传 CSV / XLSX" --> UP["数据集入库: 统一 optimize_dataframe_dtypes"]
    UP --> PROF["轻量 Profiling: 枚举样本 / 范围 / 日期格式 / 空列"]
    PROF --> DB[("SQLite 数据库 + datasets.profile_json + dataset_glossary")]

    IN -- "自然语言提问" --> CTX["上下文构建: Schema + Profiling + Glossary"]
    DB --> CTX
    CTX --> LLM["LLM 生成单条只读 SQL (精简 System Prompt)"]
    LLM --> AST{"OPT-02 sqlglot AST 检查"}

    AST -- "非单条只读 / 含危险节点" --> REJ["拦截返回 SQL_REJECTED (422)"]
    AST -- "未知表/列 + difflib 纠错建议" --> FIX["LLM 自动修正 fix_sql"]
    AST -- "静态检查通过" --> EXEC["SQLite 执行: set_authorizer 白名单 + 超时中断 + 行上限"]

    EXEC -- "执行报错" --> FIX
    EXEC -- "返回结果" --> EMPTY{"OPT-03 空结果 / 纯聚合 0 或 NULL 且含过滤?"}

    EMPTY -- "是且未探查过 (<=1次)" --> PROBE["OPT-03 探针: 拆解 WHERE 谓词试探真实值/极值"]
    PROBE --> FIX
    FIX --> AST

    EMPTY -- "否或已二次确认" --> CLEAN["DataCleaner 结果清洗"]
    CLEAN --> VIZ["OPT-05 图表识别: 时间文本序列识别 line / 数值校验"]
    VIZ --> OUT["多端返回: SQL + 数据行 + chart_hint / 图表"]
```

---

## 5. 分阶段实施路线图与验收标准

### Phase 1（P0 — 核心准确率与确定性护栏，建议优先落地）
- **包含项**：OPT-01（Profiling 与入库统一）、OPT-02（`sqlglot` 校验与幻觉纠错）、OPT-03（空结果自动探针）。
- **涉及文件**：
  - 新增：`src/sql_guard.py`、`src/empty_probe.py`、`tests/test_sql_guard.py`、`tests/test_empty_probe.py`
  - 修改：`pyproject.toml`、`requirements.txt`、`src/data_loader.py`、`src/llm_client.py`、`src/query_engine.py`、`api/datasets.py`、对应单测文件
- **开关与回滚**：通过 `DQC_SCHEMA_PROFILE_ENABLED`、`DQC_SQLGLOT_GUARD_ENABLED`、`DQC_EMPTY_PROBE_ENABLED`（默认全 `1`）可独立回退至老链路，API 响应信封零破坏性变更。
- **验收标准**：
  - 新增单测全覆盖 AST 拦截、CTE 别名放行、`did you mean` 纠错、空结果探针触发与防死循环收敛、Web 上传类型优化一致性；
  - `python -m pytest tests/ -v` 全部通过；`ruff` 与 `mypy` 无新增错误；Playwright E2E 全绿。

### Phase 2（P1 — 语义质量、图表修复与量化闭环）
- **包含项**：OPT-04（Prompt 精简 + `dataset_glossary`）、OPT-05（图表时间序列修复）、OPT-06（`eval/` 离线评测基准）。
- **涉及文件**：
  - 新增：`eval/datasets/orders_bench.json`、`eval/run_eval.py`、`eval/README.md`、`tests/test_glossary.py`
  - 修改：`src/llm_client.py`、`src/query_engine.py`、`src/visualizer.py`、`api/datasets.py`、`api/main.py`、`api/models.py`、`tests/test_visualizer.py`、`tests/test_llm_client.py`、`tests/test_api_v1.py`
- **验收标准**：
  - 运行 `eval/run_eval.py` 输出基线与优化后双臂对比报告，综合 Execution Accuracy 显著高于基线，时间趋势图识别命中率 > 90%；
  - 后端全量 `pytest`、前端 `npm test` 与 `npm run build` 全部通过。

### Phase 3（P2 — 生态扩展，按需推进）
- **包含项**：OPT-07（只读 MCP Server）。
- **涉及文件**：新增 `mcp_server/`、`tests/test_mcp_server.py`、更新 `pyproject.toml` 可选依赖与 `README.md` 说明。
- **验收标准**：MCP 客户端（或单测模拟 MCP tool call）可正常调用 4 个只读工具，并受相同的只读白名单与行数/超时边界保护。

---

## 6. 非目标（Non-Goals）与架构取舍

参考 `NVIDIA/auto-ontology` 后，以下特性经过评估**明确不纳入本阶段改造范围**，以守住 `DataQuery-Copilot` 轻量易用的核心定位：

1. **不引入 PostgreSQL / pgvector / Redis**：`auto-ontology` 面向百表级企业数仓，需要独立的 Postgres + pgvector 做向量检索与多服务编排；而 `DataQuery-Copilot` 定位是单表/轻多表本地数据与 CSV/Excel 快速分析，通过 Profiling 摘要 + 轻量 SQL 探针即可解决 80%+ 同类问题，无需增加运维门槛。
2. **不采用多轮 ReAct Agent 架构替代单轮生成**：ReAct 多轮调工具会大幅增加请求延迟（从 1–3 秒变为 8–20 秒）和 LLM Token 费用，不适合当前 Web 工作台的同步交互体验；保留“单轮直出 + 确定性护栏触发的靶向修正（最多 2 次）”是性价比最高的折中。
3. **暂不做自动跨多表外键图谱编译**：当前 `QueryEngine` 按单数据集作用域运行（`allowed_tables=(self.table_name,)`）；待未来扩展跨数据集联合查询时，可基于 OPT-01 已采集的 `distinct_ratio` 指标，平滑引入对标 `auto-ontology` 的 `fanout.py` JOIN 扇出膨胀检测。
4. **不做企业级多租户 SSO / HashiCorp Vault**：当前基于哈希 API Key 与单进程限流的轻量鉴权（`api/auth.py`）已满足内测与中小团队交付需求。
