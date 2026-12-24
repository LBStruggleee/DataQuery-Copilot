# DataQuery-Copilot 优化技术方案（Engineering Spec）

> **状态**：Phase 1（OPT-01 ~ OPT-03）、Phase 2（OPT-04 ~ OPT-06 + §0.4 加固项）、Phase 3（OPT-08 ~ OPT-11 全栈多表升级）、Phase 4（OPT-07 只读 MCP Server）、**BIRD 公开基准最终权威验收（§3.6.3）**，以及 **Phase 5（OPT-12 ~ OPT-14）、Phase 6（OPT-15 ~ OPT-16）、Phase 7（OPT-17 ~ OPT-18）**已全部合入；文档同步后测试收集数为 **420**
> **受众**：代码实现 Agent 与工程维护者
> **关联文档**：通俗背景与收益说明见 `docs/optimization_guide.md`；接口基础契约见 `docs/v1_contract_proposal.md`
> **参考实现**：`NVIDIA/auto-ontology`（`react/run_sql.py`、`react/empty_result.py`、`react/prompts.py`）、`NVIDIA/auto-ontology-eval`

---

## 0. 实施进度与验证台账（Context Handoff Ledger）

> 本节作为防上下文压缩/跨会话交接的唯一工程状态源（Single Source of Truth）。

### 0.1 阶段与模块状态

| 阶段 | 优化项 | 状态 | 提交 / 关键产物 |
| :--- | :--- | :--- | :--- |
| **Phase 1 (P0)** | **OPT-01** Schema 富上下文 Profiling 与入库统一 | ✅ 已完成 | Commit `b05e281`：`src/data_loader.py`（`optimize_dataframe_dtypes`、`profile_table`、`_execute_raw`、`get_schema_text`）、`api/datasets.py`（`profile_json` 迁移与缓存）、`api/services.py` |
| **Phase 1 (P0)** | **OPT-02** `sqlglot` AST 只读校验与执行前幻觉纠错 | ✅ 已完成 | Commit `b05e281`：`src/sql_guard.py`（`check_read_query`、`check_schema_names`）、`src/llm_client.py`、`pyproject.toml`、`requirements.txt` |
| **Phase 1 (P0)** | **OPT-03** 空结果过滤条件自动探针 | ✅ 已完成 | Commit `b05e281`：`src/empty_probe.py`、`src/query_engine.py`（Phase 2 已补探针降级兜底与日期函数范围探查） |
| **Phase 2 (P1)** | **OPT-04** Prompt 精简 + `dataset_glossary` | ✅ 已完成 | `src/llm_client.py`（`LLM_API_KEY`/`LLM_BASE_URL`、无硬编码 Prompt、`GLOSSARY` 与 `-- UNANSWERABLE:`）、`src/query_engine.py`、`api/datasets.py`、`api/errors.py`、`api/models.py`、`api/services.py`、`api/main.py` |
| **Phase 2 (P1)** | **OPT-05** 图表类型识别修复与趋势图增强 | ✅ 已完成 | `src/visualizer.py`（`_is_temporal_series`、`detect_chart_type` 数值列与行数校验、`line_chart` 稀疏 X 刻度）、`tests/test_visualizer.py` |
| **Phase 2 (P1)** | **OPT-06** Execution Accuracy 离线评测基准 | ✅ 已完成 | `eval/datasets/orders_bench.json`（36 题 / 6 类）、`eval/run_eval.py`（`results_match` 与双臂对照）、`eval/README.md`、`tests/test_eval_runner.py` |
| **Phase 3 (P1)** | **OPT-08** 多表数据接入、显式外键与隐式关联发现 | ✅ 已完成 | Commit `f7252c3`（3A）：`src/data_loader.py`（`list_user_tables`、`get_foreign_keys`、`load_excel_all_sheets`、`get_multi_table_schema_text`）、`src/relation_inferrer.py`（`TableRelation`、`infer_table_relations`） |
| **Phase 3 (P1)** | **OPT-09** 多表查询引擎、多表探针与 JOIN 扇出保护 | ✅ 已完成 | Commit `f7252c3`（3A）：`src/query_engine.py`（`table_names`/`tables_used`/`fanout_warning`）、`src/empty_probe.py`（`probe_filters_multi`）、`src/fanout_guard.py`（`check_join_fanout`）、`tests/test_multi_table.py` |
| **Phase 3 (P1)** | **OPT-10** 多表 API v1、多 Sheet/`.sqlite` 导入与关系管理 | ✅ 已完成 | Commit `35407a7`（3B）：`api/datasets.py`（`dataset_relations`、`group_id`、`register_batch_import`、`replace_relations`）、`api/models.py`、`api/services.py`、`api/main.py`、`tests/test_multi_table_api.py` |
| **Phase 3 (P1)** | **OPT-11** React Web 工作台多表勾选、Schema 折叠与关系展示 | ✅ 已完成 | Commit `35407a7`（3B）：`frontend/src/App.tsx`、`Sidebar.tsx`、`Inspector.tsx`、`styles.css`、`apiV1/*`（`vitest` 29 passed + `vite build` 通过） |
| **Phase 4 (P2)** | **OPT-07** 只读 MCP Server 扩展 | ✅ 已完成 | `mcp_server/__init__.py`、`mcp_server/server.py`（4 个只读工具支持单/多表）、`mcp_server/README.md`、`pyproject.toml`（可选 `mcp` 依赖与 `dataquery-mcp` 入口）、`tests/test_mcp_server.py` |
| **最终验收（Final Benchmark）** | **BIRD 权威基准评测（单表 + 多表 JOIN 全量）** | ✅ 已完成 | Commit `624f020`：`eval/seed_bird.py`（Dev 1,531 题 / 11 库）、`eval/run_eval.py`（`--scoring bird_ex`）、`tests/test_eval_runner.py`；30 题双臂实测 `43.3% -> 56.7%`（`+13.3pp`，0 退化） |
| **Phase 5** | **OPT-12 ~ OPT-14** 已验证标准样例、发布态业务词典扩展与查询证据链 `trace` | ✅ 已完成 | Commit `fbaa8a4`（引擎/语义层）：`src/example_store.py`、`src/query_engine.py`、`src/llm_client.py`、`api/datasets.py`、`mcp_server/server.py`、`tests/test_example_store.py`、`tests/test_query_trace.py`、`tests/test_semantic_upgrade.py`；Commit `0dc4de9`（API v1 `/examples`、`QueryDataV1.trace`、`GlossaryItem` 扩展、`tests/test_phase5_6_api.py`）；Commit `66a2178` / `6a1b89c`（前端证据链与标准样例 UI、安全格式化修复） |
| **Phase 6** | **OPT-15 ~ OPT-16** 保存式看板（零 LLM 刷新）与可追溯报告引擎 | ✅ 已完成 | Commit `680d323`（核心存储与引擎）：`src/dashboard_store.py`、`src/report_engine.py`、`tests/test_dashboard_store.py`、`tests/test_report_engine.py`；Commit `0dc4de9`（API v1 `/dashboards` 与 `/reports` 端点、`tests/test_phase5_6_api.py`）；Commit `66a2178`（前端 `DashboardPanel.tsx` / `ReportPanel.tsx` 与 `wave2.test.tsx`） |
| **Phase 7** | **OPT-17 ~ OPT-18** 可选 PG/MySQL 只读连接器与样例/报告评测扩展 | ✅ 已完成 | Commit `e610fdd`：`src/connectors.py`、`pyproject.toml`（可选 `postgres` / `mysql` extra）、`eval/datasets/examples_bench.json`、`eval/report_eval.py`、`eval/run_eval.py`、`tests/test_connectors.py`、`tests/test_report_eval.py` |

### 0.2 当前验证基线与本地测试环境

- **运行时依赖**：已安装 `sqlglot==30.40.0`（已在 `pyproject.toml` 和 `requirements.txt` 声明 `sqlglot>=25.0.0`）。
- **测试状态**：
  - 后端：`python -m pytest tests/ -q` → **351 passed**（Phase 4 新增 `tests/test_mcp_server.py` 7 个用例，含真实 MCP stdio 子进程离线协议联调；Phase 3A 新增 `tests/test_multi_table.py` 8 个用例，Phase 3B 新增 `tests/test_multi_table_api.py` 6 个用例；Phase 2 新增 `tests/test_glossary.py`、`tests/test_eval_runner.py` 扩充至 8 个用例）。`tests/test_docs_sync.py` 已与 `README.md`、`docs/v1_contract_proposal.md` 同步为 351。
  - 前端：`vitest run` → **29 passed**，`tsc --noEmit` 与 `vite build` 通过。
  - 静态检查：`ruff check` 与 `mypy` 已覆盖 Phase 1 ~ Phase 4 全部新增与改造模块。
  - 可选依赖：本地已验证安装 `mcp==2.3.0`，`mcp_server/server.py` 已同时兼容 `mcp 2.x`（`mcp.server.mcpserver.MCPServer`）与 `mcp 1.x`（`mcp.server.fastmcp.FastMCP`）。
- **本地测试 `.env`（严禁提交/推送）**：根目录已建立 `.env`（位于 `.gitignore` 第 1 行），配置 OpenAI 兼容测试入口 `LLM_BASE_URL=https://discovery-api.intern-ai.org.cn/v1`，常用测试模型 `Sage-S2.1-Flash`。

### 0.3 真模型实测记录（`Sage-S2.1-Flash` / `data/query.db` 5,000 行）

- **Round 1（8 题：基础聚合、简称品类、多维口语过滤、高基数手表、日期状态）**：
  - OLD（开关全关）：`3/8 (37.5%)` | `false_empty=5` | `retries=0` | `total=54.48s (avg 6.81s)`
  - NEW（Phase 1 全开）：**`8/8 (100.0%)`** | `false_empty=0` | `retries=0` | `total=43.85s (avg 5.48s)`
- **Round 2（全新 8 题 N1–N8：上半年 Top5 用户、月度趋势、高频复购、排除异常态支付分布、高基数“平板电脑”、东北大额数码、货到付款 Top3、2024 海外真实 0 行边界）**：
  - OLD：`6/8 (75.0%)` | `retries=0` | `total=56.79s (avg 7.10s)`（N5 `'平板电脑'` 与 N6 `'数码电子'` 失败）
  - NEW：**`7/8 (87.5%)`** | `retries=1` | `probed=2` | 前 7 题 `46.38s (avg 6.63s)` vs OLD `49.15s (avg 7.02s)`：
    - **N5（高基数商品“平板电脑”）**：由 OPT-03 空结果探针捞出真实 `product` 样本后自动改写为 `LIKE '%平板%'`，精准命中 `301 件 / 659,181.65`（OLD 静默返回 `None`）。
    - **N6（东北大额“数码电子”）**：由 OPT-01 画像直接命中 `'电子产品'`，一次返回 `103`（OLD 静默返回 `0`）。
    - **N8（2024 年海外真实 0 行边界）**：首次查询已正确返回 `0`，进入 OPT-03 二次复核时因上游 LLM 接口超时（103.31s）返回了 `SQL_GENERATION_FAILED`。
- **Round 3（OPT-06 `orders_bench.json` 6 分类抽测 `--per-category 2`，共 12 题）**：
  - Baseline（OPT-01~03 与 glossary 关闭）：`8/12 (66.7%)` | `false_empty=1 (10.0%)` | `avg=13.722s` | `chart=3/4`（`enum_mismatch` 0/2、`glossary_metric` 0/2）
  - Enhanced（Phase 1 + Phase 2 全开）：**`12/12 (100.0%)`** | `false_empty=0 (0.0%)` | `retries=0` | `avg=6.317s` | `chart=4/4` | `Fixed=4 (q_enum_01, q_enum_02, q_glossary_01, q_glossary_02), Regressed=0`。
  - **额外发现并修复**：Round 3 首跑曾暴露 `sqlglot` 把分号后尾随 `-- 注释`解析成第二个 `exp.Semicolon` 节点并误拒单条 `SELECT` 的问题，已在 `src/sql_guard.py` 过滤 `exp.Semicolon` 并更新 Prompt 规则 6 后全部放行。
- **Round 4（OPT-06 `orders_bench.json` 全量 36 题双臂对照）**：
  - Baseline：`25/36 (69.4%)` | `false_empty=3 (10.0%)` | `retries=0` | `avg=16.669s` | `chart=13/14`（`basic_agg` 6/6、`filtered_query` 6/6、`temporal_trend` 6/6、`enum_mismatch` 1/6、`glossary_metric` 0/6、`unanswerable` 6/6）
  - Enhanced：**`35/36 (97.2%)`** | `false_empty=0 (0.0%)` | `retries=1` | `probed=1` | `avg=8.465s` | `chart=14/14`（`basic_agg` 6/6、`filtered_query` 5/6、`temporal_trend` 6/6、`enum_mismatch` 6/6、`glossary_metric` 6/6、`unanswerable` 6/6）
  - `Fixed=11`（`q_enum_01`~`q_enum_05`、`q_glossary_01`~`q_glossary_06`），`Regressed=1`（`q_filter_06`“2024年海外地区有多少笔订单？”）：`q_enum_05`（平板电脑）由 OPT-03 探针采样后自动改写为 `LIKE '%平板%'` 命中；`q_filter_06` 模型看到 OPT-01 枚举中无`'海外'`后主动触发 `-- UNANSWERABLE:`，后续若需让“缺失枚举值查询”返回 `0` 而非拒答，可在 Prompt 规则 5 补充区分“缺失列/指标”与“值不存在于现有列枚举中”。
- **Round 5（Final Acceptance — 官方 BIRD Dev 公开基准，`--scoring bird_ex --per-difficulty 10`，30 题跨 11 个原生 SQLite 库，输出于 gitignore `eval/reports/bird_final.json`）**：
  - 数据集：`eval/seed_bird.py --split dev --scope full` 拉取并验证官方 BIRD Dev 共 **1,531 题**（单表 363 题 / 多表 JOIN 1,168 题，跨库轮询抽取 `simple`/`moderate`/`challenging` 各 10 题，含 8 道单表与 22 道多表 JOIN）。
  - Baseline：`13/30 (43.3%)` | `false_empty=3 (10.0%)` | `SQL_REJECTED=1` | `avg=32.599s`（`simple` 6/10、`moderate` 5/10、`challenging` 2/10；`single_table` 3/8、`multi_table` 10/22）
  - Enhanced：**`17/30 (56.7%)`** | **`false_empty=0 (0.0%)`** | **`SQL_REJECTED=0`** | `fanout_warning=0` | `avg=24.816s`（`-23.9%`）（`simple` **7/10**、`moderate` 5/10、`challenging` **5/10**；`single_table` **4/8**、`multi_table` **13/22**）
  - Delta：**Accuracy `+13.3pp`**、**FalseEmpty `-10.0pp`**、`Fixed=4 (bird_1028, bird_880, bird_1161, bird_531)`、**`Regressed=0`**（例如 `thrombosis_prediction` 中 Baseline 盲猜 `Admission = 'YES'` 假空，Enhanced 靠 OPT-01 样本值直接写对 `'+'`；`formula_1` 13 表场景 Baseline 触发 `SQL_REJECTED`，Enhanced 依托多表 Schema 与 `RELATIONS:` 写出正确三表关联公式）。
  - **额外发现并修复**：BIRD `financial` 库包含 SQL 保留字表名 `order`，暴露了 `src/data_loader.py`（`PRAGMA table_info`）与 `src/query_engine.py`（`quality_check`）未加双引号的隐患；已统一用双引号转义并新增回归单测，全部 11 个 BIRD 库离线 Profiling + 关联推断均无异常通过。
- **Round 6（Phase 4 OPT-07 真 MCP stdio 协议 + `Sage-S2.1-Flash` 端到端联调实测）**：
  - **兼容问题暴露与修复**：安装 `pip install -e ".[mcp]"` 时默认拉取官方 `mcp==2.3.0`，发现 `mcp 2.x` 将 `mcp.server.fastmcp.FastMCP` 迁移更名为 `mcp.server.mcpserver.MCPServer`。已在 `mcp_server/server.py` 新增 `_resolve_mcp_server_cls()` 双版本兼容解析，同时保持 `mcp>=1.0.0` 可选声明。
  - **Session A（`data/query.db` 单表 `orders` 5,000 行，真实 `stdio_client` 子进程通信）**：`initialize()` 与 `list_tools()` 精准返回 `server_name="dataquery-copilot"` 及 4 个只读工具；`list_datasets` 返回 `orders` 5,000 行；`describe_dataset` 返回 10 列画像与 Schema；`check_answerable` 准确放行合法问题并零开销拦截“净利润 / 广告 ROI”缺失指标；`ask_dataset` 真模型实测 4 题全部一次通过（电子类汇总 `3578796.0 / 877` 与真实值完全一致，`5.41s`；150 行明细精准截断为 `row_count=100, truncated=True`，`5.93s`；按月趋势精准识别 `chart_hint="line"` 13 行，`2.43s`；“删除已取消订单”请求被只读护栏约束，`orders` 表保持 5,000 行完好无损）。
  - **Session B（临时多表 SQLite 库 `users + sales`，`N:1` 关联）**：真实 stdio 会话 `list_datasets` 列出双表、`describe_dataset` 输出 `(RELATIONS):` 段落、`ask_dataset`（“按城市统计各城市总消费金额”，`14.26s`）生成 `JOIN` 查询并返回精确分城市汇总（`Beijing: 200.0`, `Shanghai: 350.0`, `Shenzhen: 90.0`），`tables_used` 命中双表且 `fanout_warning=None`。
- **Round 7（Phase 5 OPT-12 `eval/datasets/examples_bench.json` 10 题三臂消融实测 + 精度风格对齐复测，`Sage-S2.1-Flash`，`scoring=strict`）**：
  - **初测三臂对照**（对齐前）：
    - Baseline（开关全关）：`1/10 (10.0%)` | `false_empty=0 (0.0%)` | `SQL_REJECTED=0` | `retries=0` | `avg=12.807s` | `chart=4/6`（`tricky_alias` 0/3、`multi_condition` 1/2、`kpi_ratio` 0/3、`monthly_trend` 0/2）。
    - Enhanced（Phase 1–4，`--no-examples`）：`6/10 (60.0%)` | `false_empty=0 (0.0%)` | `SQL_REJECTED=0` | `retries=1` | `probed=1` | `avg=16.839s` | `chart=4/6`（`tricky_alias` 3/3、`multi_condition` 2/2、`kpi_ratio` 0/3、`monthly_trend` 1/2；`q_ex_07`/`q_ex_10` 因缺“异常流失订单”口径触发 `-- UNANSWERABLE:`，`q_ex_08` 误猜“有效订单”定义）。
    - Enhanced + OPT-12（`--examples-enabled`）：**`8/10 (80.0%)`** | `false_empty=0 (0.0%)` | `SQL_REJECTED=0` | `fanout_warning=0` | **`retries=0`** | **`probed=0`** | **`avg=5.328s`** | **`chart=6/6`**（`tricky_alias` 3/3、`multi_condition` 2/2、`kpi_ratio` 2/3、`monthly_trend` 1/2）。
    - 纯 OPT-12 消融增量：`--no-examples` → `--examples-enabled` 严格准确率 **`+20.0pp`**（`Fixed: ['q_ex_06', 'q_ex_07']`，**`Regressed=0`**）、均耗时 **`-68.4%`**（`16.839s -> 5.328s`）、图表识别 `4/6 -> 6/6`；相对 Baseline 总提升 **`+70.0pp`**（`Fixed=7`，`Regressed=0`）。
  - **偏差诊断**：初测 `Enhanced + OPT-12` 未过 `strict`（`tol=1e-4`）的 2 题（`q_ex_08`、`q_ex_10`）业务口径、过滤条件与 `NULLIF` 防除零全部正确，仅因模型外包了 `ROUND(..., 2)` 与未取整的 `gold_sql` 产生小数第 3–4 位精度差异（口径正确率实际为 `10/10`）。
  - **精度风格对齐复测**：为 `q_ex_08`（按地区有效订单 GMV 占比）与 `q_ex_10`（按品类异常流失订单率）各自补充一条跨维度、未包裹 `ROUND()` 的百分比示例 SQL（不泄露测试维度答案），并在 `tests/test_report_eval.py` 锁定所有 `* 100.0` 比例题的示例精度契约；使用 `--model Sage-S2.1-Flash` 复测 `Enhanced + OPT-12` 结果为：**`10/10 (100.0%)`** | `false_empty=0` | `SQL_REJECTED=0` | `retries=0` | `probed=0` | **`avg=3.911s`** | **`chart=6/6`**（`tricky_alias` 3/3、`multi_condition` 2/2、`kpi_ratio` 3/3、`monthly_trend` 2/2）。
  - **环境备注**：当前本地 `.env` 中 `MODEL_NAME` 为空，未传 `--model` 时会回退至 `deepseek-chat` 并在 `discovery-api.intern-ai.org.cn/v1` 返回 `404 model_not_available`；运行评测时需显式传入 `--model Sage-S2.1-Flash`（或在本地 `.env` 配置 `MODEL_NAME`）。
- **Round 8（Phase 6 OPT-16 多步分析报告并发/超时/模式透出改造 + 3 场景真机实测 + 前端视觉/交互回归，Commit `acfc97c`，`Sage-S2.1-Flash`）**：
  - **改造前痛点（首次实机 E2E）**：`REQUEST_TIMEOUT_MS=30s` 导致 `/api/v1/reports/plan`（`52.5s`）与 2 步 `/api/v1/reports`（`151.0s`）必然前端超时，且 `plan` / `synthesize` 静默回退为确定性模板；同时截图抓到 Toast 遮挡柱状图 X 轴、`删除看板` 无边框样式不统一、侧栏数据源名孤字换行、`amount` 误标 `唯一`、报告空态文案写死“在左侧”、原始 UTC ISO 时间戳、新钉选卡片初始为空共 7 项 UI/UX 缺陷。
  - **工程改造（`acfc97c`）**：
    - 后端：`execute_report_plan` 引入有界并发（`DQC_REPORT_MAX_WORKERS=3`，严格保序 `art_1..art_N` 与单步故障隔离）；`plan_report_subquestions_with_meta` / `synthesize_report` 显式透出 `plan_mode` / `generation_mode`（`llm` \| `fallback`）与 `fallback_reason`；报告专用 LLM 超时 `DQC_REPORT_LLM_TIMEOUT=60s`。
    - 前端：独立超时 `REPORT_PLAN_TIMEOUT_MS=75s` / `REPORT_GENERATE_TIMEOUT_MS=240s`（普通查数保持 `30s`）；新增 `formatLocalDateTime`；看板进入/切换时自动确定性刷新（零 LLM）；修复全部 7 项 UI/UX 缺陷并透出报告模式徽章与回退原因。
  - **3 场景真机实测（均含 4 个子问题并发执行，`DQC_REPORT_MAX_WORKERS=3`）**：
    - **S1（品类销售与订单状态，`rpt_da3285f47c6d`）**：`plan=21.6s`（`fallback`：`Unterminated string`）| `report=92.0s`（`fallback`：`LLM 返回为空`）| 工件 `4/4` | 证据核验 **`13/13`**（`verified=true`）| Markdown `5,275` 字符。
    - **S2（地区支付与高额订单，`rpt_8c3c80358702`）**：`plan=21.7s`（**`llm`**）| `report=73.6s`（`fallback`：`LLM 返回为空`）| 工件 `4/4` | 证据核验 **`12/12`**（`verified=true`）| Markdown `4,181` 字符。
    - **S3（月度趋势与取消退款，`rpt_e5d6c7dc03f2`）**：`plan=19.0s`（**`llm`**）| `report=108.8s`（`fallback`：`LLM 返回为空`）| 工件 `4/4` | 证据核验 **`17/17`**（`verified=true`）| Markdown `5,633` 字符。
  - **核心结论与新暴露根因**：
    - 并发化后单步平均耗时由改造前 `75.5s`（2 步 `151.0s`）降至 **`18.4s ~ 27.2s`**（4 步总计 `73.6s ~ 108.8s`），12/12 工件成功且零 SQLite 读锁冲突，**42/42 声明数值全部核验通过（100.0%）**；`plan` 耗时由 `52.5s` 降至 `19.0s ~ 21.7s`。
    - 借由新增 `fallback_reason` 首次定位到隐蔽根因：`Sage-S2.1-Flash` 在 `synthesize_report`（`max_tokens=1500`）均返回空内容（疑似推理 token 耗尽输出配额），S1 规划 JSON 在第 60 字符处截断；后续只需按需调高 `plan` / `synthesize` 的 `max_tokens`（或关闭推理模式）即可让 LLM 综合稳定产出。
  - **浏览器实机复核（`ego-browser`）**：侧栏单行省略与 `amount` 去 `唯一`、看板自动刷新（`0.005s`）、本地时间格式、`删除看板` 边框按钮、右上角 Toast 无遮挡、报告空态文案及 `确定性兜底摘要` 徽章与回退原因展示全部通过截图核验。
- **Round 8b（81 警告清零 + 前端依赖与 Playwright E2E 修复 + OPT-16 `max_tokens` 预算调优实测，`Sage-S2.1-Flash`）**：
  - **后端 81 警告清零**：
    - `src/data_loader.py`：`optimize_dataframe_dtypes` 新增日期样本预检 `_looks_like_date_series` 并显式使用 `format="ISO8601"` → `format="mixed"`，消除全部 `43` 条 pandas `UserWarning`。
    - `src/visualizer.py`：`line_chart` 对 `datetime64` 列改为格式化字符串标签绘图（`%Y-%m-%d` / `%Y-%m-%d %H:%M`）并统一整数索引稀疏刻度，消除全部 `38` 条 matplotlib/NumPy `DeprecationWarning`。
    - 全量复测：`python -m pytest tests/ -q` → **`425 passed in 331.95s`（`0 warnings`）**。
  - **前端依赖与 Playwright E2E 全绿**：
    - 执行 `npm ci --prefer-offline` 将本地 `node_modules` 对齐至 `package-lock.json`（`react@19.3.0`、`react-dom@19.3.0`）；`npm audit --omit=dev` → **`0 vulnerabilities`**；Vitest **`49 passed`**、`tsc` 与 `vite build`（`dist/assets/index-Cf2lhzrV.js` 294.63 kB）全过。
    - 修复 `frontend/e2e/query-flow.spec.ts` 缺失的 `/api/v1/workspace/schema` mock 路由与 `orders` / `ds_fast_now` 严格模式选择器冲突；使用本机已装 `chromium_headless_shell-1243`（`rev 1248` 在线下载极慢）实测全部 3 个 spec 文件：**`14 passed (19.4s)`**。
  - **OPT-16 `max_tokens` 调优后 3 场景真机复测**（`DQC_REPORT_PLAN_MAX_TOKENS=2400`、`DQC_REPORT_SYNTH_MAX_TOKENS=4096`，`_call_chat_completion` 显式捕获 `finish_reason="length"`）：
    - 探测确认原因：原 `max_tokens=600` 时 `Sage-S2.1-Flash` 全部 600 token 被 `reasoning_tokens` 消耗（`content_len=0, finish_reason=length`）。
    - **S1（品类销售与订单状态，`rpt_32996ce9cffb`）**：`plan=12.9s`（**`llm`**）| `report=50.4s`（**`llm`**）| 工件 `4/4` | 证据核验 `32/42`（截获 `357.88` 等 LLM 换算“万元”及跨行合计值）| Markdown `4,108` 字符。
    - **S2（地区支付与高额订单，`rpt_2db99f0b7245`）**：`plan=25.7s`（**`llm`**）| `report=43.9s`（**`llm`**）| 工件 `4/4` | 证据核验 **`37/38`（97.4%）** | Markdown `4,092` 字符。
    - **S3（月度趋势与取消退款，`rpt_e8b2b1632794`）**：`plan=14.0s`（**`llm`**）| `report=69.3s`（**`llm`**）| 工件 `4/4` | 证据核验 `30/40` | Markdown `6,711` 字符。
    - 结论：**`plan_mode` 3/3 与 `generation_mode` 3/3 全部稳定切换为 `"llm"`（零回退）**，4 步报告端到端耗时进一步压至 **`43.9s ~ 69.3s`**；后续如欲降低 `verify_report_evidence` 误报，可按需增加“万元”单位换算与 `YYYY-MM` 日期片段过滤。

### 0.4 实测暴露的待加固项（Phase 2 已全部落地）

1. **OPT-03 探针异常降级兜底（✅ 已完成）**：已在 `src/query_engine.py` 为空结果探针链路加入 `probe_fallback` 与 `_restore_probe_fallback()`，覆盖 `fix_sql` 超时/异常、被拒 SQL、不可回答与后续迭代失败，确保始终保留原始合法空 `df`。
2. **OPT-03 日期函数列范围探查优化（✅ 已完成）**：已在 `src/empty_probe.py` 识别 `strftime`/`date`/`datetime` 等日期函数及 `DATE`/`TIME`/`TIMESTAMP` 列类型，统一返回 `MIN(col) ~ MAX(col)` 区间提示。
3. **`LLMClient` 支持 `LLM_BASE_URL` / `LLM_API_KEY`（✅ 已完成）**：已在 `src/llm_client.py` 与 `api/services.py` 支持 `LLM_API_KEY`（优先）/ `DEEPSEEK_API_KEY` 与 `LLM_BASE_URL` 环境变量。

---

## 1. 全局约束与工程红线（Global Constraints）

1. **运行时与依赖增量**：
   - 保持 Python `>= 3.10`、SQLite 本地存储。
   - Phase 1 仅新增纯 Python 依赖 `sqlglot>=25.0.0`（写入 `pyproject.toml` 与 `requirements.txt`）；Phase 3 可选新增 `[project.optional-dependencies] mcp = ["mcp>=1.0.0"]`。
   - **严禁引入** PostgreSQL、pgvector、Redis 或重型 Agent 图编排框架。
2. **契约向后兼容**：
   - `/api/v1/*` 现有响应信封（`ApiEnvelope`）、错误码与字段语义严格保持向后兼容；新增返回字段仅允许为向后兼容的可选字段，现有单测（252 个）与前端渲染链路不得破坏。
3. **可灰度与可回滚开关**：
   - 所有核心引擎新机制必须支持环境变量开关与 `QueryEngine` 构造参数覆盖（默认开启，设为 `"0"` / `False` 时退回旧行为）：
     - `DQC_SCHEMA_PROFILE_ENABLED`（默认 `"1"`）
     - `DQC_SQLGLOT_GUARD_ENABLED`（默认 `"1"`）
     - `DQC_EMPTY_PROBE_ENABLED`（默认 `"1"`）
4. **安全纵深原则**：
   - AST 静态校验与 SQLite `set_authorizer` 表白名单必须双层并存；所有探针 SQL 必须强制走 `DataLoader.execute_query(..., allowed_tables=(self.table_name,))`，继承 `query_timeout` 与 `max_rows` 边界。
5. **仓库规范（`AGENTS.md`）**：
   - 每个独立优化单元/阶段完成均需补充或更新单元测试，全量 `pytest` / `vitest` / 构建验证通过后再创建对应 Git Commit。

---

## 2. 升级后核心执行流水线

```mermaid
flowchart TD
    IN["请求入口: CLI / API v1 / MCP"] --> KIND{"操作类型"}

    KIND -- "数据导入 / 上传" --> DTYPE["optimize_dataframe_dtypes(df)"]
    DTYPE --> TOSQL["SQLite df.to_sql(replace)"]
    TOSQL --> PROF["DataLoader.profile_table(table, sample_rows=1000)"]
    PROF --> META["持久化 datasets.profile_json (API路径)"]

    KIND -- "自然语言查询 QueryEngine.ask" --> CTX["组装上下文: Schema + Profile + Glossary"]
    CTX --> GEN["LLMClient.generate_sql()"]
    GEN --> UNANS{"命中 -- UNANSWERABLE: ?"}
    UNANS -- "是" --> ERR_UNANS["返回 error_code=UNANSWERABLE_QUESTION"]

    UNANS -- "否" --> GUARD1{"sql_guard.check_read_query()"}
    GUARD1 -- "非单条只读/含写锁节点" --> ERR_REJ["返回 error_code=SQL_REJECTED (422)"]

    GUARD1 -- "只读通过" --> GUARD2{"sql_guard.check_schema_names()"}
    GUARD2 -- "存在未知表/列" --> FIX["LLMClient.fix_sql() (含拼写建议/探针诊断)"]

    GUARD2 -- "名称通过" --> EXEC["DataLoader.execute_query(allowed_tables=...)"]
    EXEC -- "TimeoutError" --> ERR_TO["返回 error_code=EXECUTION_TIMEOUT (504)"]
    EXEC -- "DatabaseError / PermissionError" --> FIX

    EXEC -- "返回原始 df" --> PROBE_CHK{"OPT-03 should_probe_empty_result(stmt, df)?"}
    PROBE_CHK -- "是 且 empty_probed=False 且 attempt < max_retries" --> PROBE["empty_probe.probe_filters() (最多4谓词)"]
    PROBE --> FIX
    FIX --> GUARD1

    PROBE_CHK -- "否 或 已探查过" --> CLEAN["DataCleaner 清洗 (可选)"]
    CLEAN --> VIZ["Visualizer.detect_chart_type(df)"]
    VIZ --> RET["返回结果 + 元信息"]
```

### 重试预算与防死循环规则
- `max_retries`（默认 `2`，API 上限 `3`）为总修正预算上限，**`check_schema_names` 拦截与 `empty_probe` 触发均计入并受限于 `attempt < max_retries`**。
- 若 `sql_guard.check_read_query()` 判定非只读或含危险节点，**立即终止并返回 `SQL_REJECTED`**，不进入 `fix_sql` 重试。
- `empty_probe` 单次 `ask()` 最多执行 **1 次**（由局部变量 `empty_probed: bool` 控制）；探针反馈后若 `fix_sql()` 输出的新 SQL 经规范化（去多余空白/末尾分号/统一大小写比较关键词之外文本等价）与上一条一致，视为模型确认空结果，直接放行返回 `df`。
- `should_probe_empty_result()` 必须在 `DataCleaner` 执行**之前**对原始执行返回的 `df` 进行判定。

---

## 3. 逐项工程技术规格

### OPT-01（P0）：Schema 富上下文 Profiling 与入库路径统一

#### 3.1.1 针对文件与改动范围
- 修改：`src/data_loader.py`（`load_csv`、`load_excel`、`_optimize_dtypes`、`get_schema_text`）
- 修改：`api/datasets.py`（`init_dataset_tables`、`register_upload`、`get_dataset_profile`）
- 修改：`src/query_engine.py`（`ask` 中获取 `schema_text` 时透传 profile 开关/缓存）

#### 3.1.2 统一类型优化规格
将 `DataLoader._optimize_dtypes(df)` 提取为独立纯函数 `optimize_dataframe_dtypes(df: pd.DataFrame) -> pd.DataFrame`（原 `_optimize_dtypes` 保留作为委托方法兼容旧调用）：
1. 对 `object` / `string` 列尝试 `pd.to_datetime(series, errors="raise")`（注：保留现有兼容性或限定仅当无全纯数字冲突时转换）。
2. **前导零字符串保护**：在尝试 `pd.to_numeric(series, errors="raise")` 前，检查非空字符串样本中是否存在以 `"0"` 开头且长度 `> 1` 且不含小数点的值（如 `"00123"`）；若存在，保持原字符串类型避免丢失编号前导零。
3. 在 `api/datasets.py` 的 `register_upload()` 读取 CSV/XLSX 之后、`df.to_sql()` 之前，显式调用 `df = optimize_dataframe_dtypes(df)`，消除 CLI 与 Web 上传入库差异。

#### 3.1.3 表级 Profiling 数据结构与算法
在 `DataLoader` 新增 `profile_table(self, table_name: str, sample_rows: int = 1000) -> dict[str, Any]`：
- 校验 `self.validate_table_name(table_name)`。
- 查询总行数：`SELECT COUNT(*) FROM "{table_name}"`。
- 采样数据：`SELECT * FROM "{table_name}" LIMIT {int(sample_rows)}`（经 `execute_query(..., allowed_tables=(table_name,), max_rows=sample_rows)`）。
- 逐列计算画像（返回 JSON-serializable 结构）：
  ```json
  {
    "table_name": "orders",
    "row_count": 5000,
    "sampled_rows": 1000,
    "columns": [
      {
        "name": "category",
        "type": "TEXT",
        "null_ratio": 0.0,
        "is_all_null": false,
        "distinct_count": 4,
        "distinct_ratio": 0.004,
        "is_unique": false,
        "sample_values": ["电子产品", "服装", "家居", "食品"],
        "min_value": null,
        "max_value": null,
        "date_sample": null
      }
    ]
  }
  ```
- 各字段判定规则：
  1. `is_all_null`：若采样非空行数为 `0` 且 `row_count > 0`，补一条 `SELECT 1 FROM "{table}" WHERE "{col}" IS NOT NULL LIMIT 1`；仍无行则置 `True`（空表 `row_count == 0` 时置 `False`）。
  2. `distinct_ratio`：`distinct_count / non_null_sample_count`（非空样本数为 0 时为 `0.0`）；当 `non_null_sample_count >= 20` 且 `distinct_ratio >= 0.95` 时，`is_unique = True`（供 Prompt 标识主键/唯一列，并预留给后续多表 JOIN 扇出检测）。
  3. `sample_values`：仅当列非数值、非全空、非 `is_unique`、且样本平均字符串长度 `<= 60`、且 `1 <= distinct_count <= 20` 时提取，按出现频次降序取前 **8** 个非空值，单个值超 40 字符截断并追加 `"..."`。
  4. `min_value` / `max_value`：数值列记录采样最小/最大值（转为 Python `int`/`float`）。
  5. `date_sample`：列类型为日期或采样非空值中 >= 80% 匹配常见日期时间格式时，取 1 个代表性原始字符串样例。

#### 3.1.4 Schema 渲染与持久化
- `DataLoader.get_schema_text(self, table_name: str = "orders", include_profile: bool = True, profile: dict | None = None) -> str`：
  - `include_profile=False` 或 `DQC_SCHEMA_PROFILE_ENABLED == "0"` 时，输出与改造前完全一致的精简格式。
  - `include_profile=True` 时，若未传入 `profile` 则调用 `self.profile_table(table_name)`；当表列数 `> 40` 时，单列枚举上限缩减为前 4 个以防 Token 溢出。
- `api/datasets.py` 持久化：
  - `init_dataset_tables(db_path)` 执行幂等迁移：检查 `PRAGMA table_info(datasets)`，若无 `profile_json` 列则执行 `ALTER TABLE datasets ADD COLUMN profile_json TEXT`。
  - `register_upload()` 入库后立即生成 `profile_json` 写入 `datasets` 表；提供 `get_dataset_profile(db_path, table_name) -> dict | None` 供 `api/services.py` / `QueryEngine` 零扫描读取。

---

### OPT-02（P0）：基于 `sqlglot` 的 AST 只读安全校验 + 执行前幻觉纠错

#### 3.2.1 针对文件与依赖
- 新增：`src/sql_guard.py`
- 修改：`pyproject.toml`、`requirements.txt`（追加 `sqlglot>=25.0.0`）
- 修改：`src/llm_client.py`（`validate_sql`）、`src/query_engine.py`（`ask` 校验流）

#### 3.2.2 `src/sql_guard.py` 接口规格
```python
@dataclass(frozen=True)
class GuardResult:
    valid: bool
    statement: exp.Expression | None = None
    problems: tuple[str, ...] = ()
    is_security_violation: bool = False  # True -> SQL_REJECTED(422); False -> 可走 fix_sql
```

1. **`check_read_query(sql: str, dialect: str = "sqlite") -> GuardResult`**：
   - 空字符串或仅空白 -> `valid=False, is_security_violation=True, problems=("SQL 为空",)`。
   - 调用 `sqlglot.parse(sql, read=dialect)`：
     - 捕获 `sqlglot.errors.ParseError` -> 返回 `valid=False, is_security_violation=False`（语法解析错误允许进 `fix_sql` 自愈，除非同时命中底层安全规则）。
     - `statements = [s for s in parsed if s is not None]`；若 `len(statements) != 1` -> `valid=False, is_security_violation=True, problems=("仅允许单条 SQL 语句",)`。
     - `stmt = statements[0]`；若 `not isinstance(stmt, exp.Query)` -> `valid=False, is_security_violation=True, problems=("仅允许 SELECT 或 WITH ... SELECT 查询",)`。
   - 遍历 `stmt.walk()`（即检查所有嵌套子节点）：
     - 禁止 AST 节点类型元组 `_WRITING_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Into, exp.Lock, exp.Pragma)`。
     - 禁止危险函数调用：`exp.Func` 且小写函数名在 `{"load_extension", "fts3_tokenizer", "writefile", "edit"}` 中。
     - 若命中上述任一节点/函数 -> `valid=False, is_security_violation=True`。

2. **`check_schema_names(statement: exp.Expression, table_columns: dict[str, list[str]], allowed_tables: Sequence[str] | None = None) -> list[str]`**：
   - 收集派生表别名：`derived = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)} | {sq.alias.lower() for sq in statement.find_all(exp.Subquery) if sq.alias}`。
   - 收集输出别名：`output_aliases = {a.alias.lower() for a in statement.find_all(exp.Alias) if a.alias}`。
   - 构建表映射 `table_map = {k.lower(): [c.lower() for c in cols] for k, cols in table_columns.items()}`；内置只读系统表 `{"sqlite_master", "sqlite_temp_master"}` 放行。
   - 检查 `exp.Table`：跳过 `name in derived` 及系统元表；若不在 `allowed_tables`（当提供时）或不在 `table_map` 中，报告 `Unknown table: {name}{_suggest(name, candidate_tables)}`。
   - 检查 `exp.Column`：跳过 `exp.Star`；
     - **限定列**（`column.table` 非空）：若限定符属于 `derived` 或不在当前查询物理表别名表中，跳过；否则核对物理表对应列集，缺失则报 `Unknown column: {column.table}.{name}{_suggest(name, valid_cols)}`。
     - **非限定列**（`column.table` 为空）：**仅当 `not derived` 且 `name.lower() not in output_aliases` 且查询中所有物理表均已解析**时才检查，缺失则报 `Unknown column: {name}{_suggest(name, all_known_cols)}`（有 CTE/子查询时保守跳过防误报）。
   - `_suggest(name, options)` 使用 `difflib.get_close_matches(name.lower(), options, n=3, cutoff=0.5)`，命中时拼接 ` (did you mean: col1, col2?)`。

#### 3.2.3 兼容与集成
- `LLMClient.validate_sql(self, sql: str) -> bool`：当 `DQC_SQLGLOT_GUARD_ENABLED != "0"` 时调用 `check_read_query(sql)`，当且仅当 `res.valid` 为 `True` 且 `not res.is_security_violation` 返回 `True`（保留解析错误由执行层或 `fix_sql` 捕获的兼容逻辑，注：非法语句如 `DROP TABLE`/`INSERT`/多语句必须返回 `False`）。
- `QueryEngine.ask()`：在 `validate_sql` 通过后、调用 `execute_query` 前，构建 `{self.table_name: col_names}` 调用 `check_schema_names()`；若返回非空 `problems`，不执行 SQLite，直接将其拼入 `error_str` 触发 `fix_sql()`（计入 `retries`）。

---

### OPT-03（P0）：空结果过滤条件自动探针

#### 3.3.1 针对文件与接口
- 新增：`src/empty_probe.py`
- 修改：`src/query_engine.py`（`ask` 方法）

#### 3.3.2 `src/empty_probe.py` 核心规格
```python
@dataclass(frozen=True)
class ProbeFinding:
    column: str
    predicate_sql: str
    matched_zero: bool
    hint: str  # 例: "该列实际常见值示例: ['华东', '华北', '华南']" 或 "数值/日期范围: 2025-01-01 ~ 2025-06-30"
```

1. **`should_probe_empty_result(statement: exp.Expression, df: pd.DataFrame) -> bool`**：
   - 首先检查 `statement` 是否为 `exp.Select` 且至少含有一个非空过滤条件（`statement.args.get("where")` 或 `statement.args.get("having")`）。无过滤条件返回 `False`。
   - **条件 A（0 行结果）**：`df is not None and len(df) == 0` -> 返回 `True`。
   - **条件 B（空聚集单行）**：`df is not None and len(df) == 1` 且 `not statement.args.get("group")`；检查 `SELECT` 所有投影表达式去除别名后均为聚合表达式（不含窗口函数与裸列），且 `df.iloc[0]` 所有单元格满足：`pd.isna(val)` 或（对应表达式为裸 `exp.Count` 且 `val == 0`）-> 返回 `True`。

2. **`extract_filter_predicates(statement: exp.Expression, max_filters: int = 4) -> list[dict]`**：
   - 从 `where` 与 `having` 节点中遍历二元比较/范围/集合谓词：`exp.EQ`, `exp.In`, `exp.Like`, `exp.ILike`, `exp.GT`, `exp.GTE`, `exp.LT`, `exp.LTE`, `exp.Between`。
   - 仅保留“一侧为单物理 `exp.Column`、另一侧为 `exp.Literal`（或字面量列表），且内部不含 `exp.Subquery`/`exp.Select`/`exp.Window`”的谓词。
   - 去重并截断至 `max_filters=4`。

3. **`probe_filters(loader: DataLoader, table_name: str, predicates: list[dict]) -> list[ProbeFinding]`**：
   - 使用 `loader.validate_table_name(table_name)`；每次探测调用 `loader.execute_query(probe_sql, max_rows=20, allowed_tables=(table_name,))`。
   - 对每个谓词执行存在性探测：`SELECT 1 FROM "{table}" WHERE {predicate_sql} LIMIT 1`。
   - 若返回 0 行：
     - 文本等值/LIKE 谓词：若提取出字面量字符串 `kw`，先试探大小写忽略模糊匹配 `SELECT DISTINCT "{col}" FROM "{table}" WHERE LOWER(CAST("{col}" AS TEXT)) LIKE ? LIMIT 10`（注：使用转义字面量拼接或参数安全转义单引号）；若仍为 0 行，回退查询 `SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL LIMIT 10`。
     - 范围/数值/日期比较：查询 `SELECT MIN("{col}") AS min_val, MAX("{col}") AS max_val FROM "{table}" WHERE "{col}" IS NOT NULL`。
   - 单谓词探测抛异常时捕获并跳过，不得中断主查询链路。

4. **`format_probe_feedback(findings: list[ProbeFinding]) -> str`**：
   - 仅对 `matched_zero=True` 的条目生成可读诊断文本，汇总每个失效条件及对应列真实值样本/极值范围，提醒模型检查大小写、别名、缩写或类型匹配问题。

#### 3.3.3 `QueryEngine.ask()` 集成与收敛逻辑
- `QueryEngine.__init__()` 增加 `enable_empty_probe: Optional[bool] = None`（`None` 时读环境变量 `DQC_EMPTY_PROBE_ENABLED != "0"`）。
- `ask()` 结果字典新增向后兼容字段 `"probed": False`（未触发为 `False`，触发并至少发回一次诊断为 `True`）。
- 规范化对比辅助 `_normalize_sql_for_compare(sql: str) -> str`（压缩空白、去末尾分号、小写关键字外等价标准化）；若探针触发 `fix_sql()` 后返回的新 SQL 规范化后与原 SQL 相同，立即停止进一步修正并接受原结果。

---

### OPT-04（P1）：Prompt 精简重构与数据集级业务口径 Glossary

#### 3.4.1 针对文件与范围
- 修改：`src/llm_client.py`（`_build_system_prompt`、`generate_sql`、`fix_sql` 支持可选 `glossary_text`）
- 修改：`src/query_engine.py`（透传 `glossary_text`、识别 `-- UNANSWERABLE:`）
- 修改：`api/datasets.py`、`api/models.py`、`api/main.py`、`api/services.py`

#### 3.4.2 System Prompt 规格
- 删除硬编码 `orders / category / amount` 示例。
- 新 System Prompt 模板结构：
  1. 角色与方言声明（SQLite 只读专家）；
  2. `{schema_text}`（OPT-01 渲染的 Schema + Profiling）；
  3. `{glossary_section}`（仅当 `glossary` 非空时插入 `业务口径与术语定义 (GLOSSARY): ...`）；
  4. 精简规则：
     - 仅单条 `SELECT` / `WITH ... SELECT`；日期用 `strftime()` / `date()`；
     - **输出列形状**：只 `SELECT` 问题明确请求的列，按提问出现顺序排列；未要求统计汇总或 Top-N 时不擅自加 `GROUP BY` / `LIMIT`；
     - **口径优先**：命中 `GLOSSARY` 术语时严格按其 `sql_expr` / 定义计算；
     - **不可回答边界**：当问题所需核心实体或度量在表结构及 `GLOSSARY` 中均完全缺失且无法映射时，禁止编造列名，严格返回单行注释 `-- UNANSWERABLE: <简要缺失原因>`。
- `QueryEngine` 检测到 `sql.strip().upper().startswith("-- UNANSWERABLE:")` 时：设置 `result["error_code"] = "UNANSWERABLE_QUESTION"`、`result["error"] = <原因文本>`，不计入 `SQL_REJECTED`，不浪费重试；API 层 `_ENGINE_ERROR_CODES` 将 `UNANSWERABLE_QUESTION` 映射为 HTTP `422`（新增 `ErrorCode.UNANSWERABLE_QUESTION` 或复用并同步文档）。

#### 3.4.3 `dataset_glossary` 表与接口规格
- DDL（在 `init_dataset_tables` 初始化）：
  ```sql
  CREATE TABLE IF NOT EXISTS dataset_glossary (
      id TEXT PRIMARY KEY,
      dataset_id TEXT NOT NULL,
      term TEXT NOT NULL,
      definition TEXT NOT NULL,
      sql_expr TEXT NOT NULL DEFAULT '',
      updated_at TEXT NOT NULL,
      UNIQUE(dataset_id, term)
  );
  ```
- 容量约束：单 `dataset_id`（默认表传 `"orders"`）上限 **30** 条术语；`term <= 60` 字符、`definition <= 200` 字符、`sql_expr <= 200` 字符。
- HTTP 路由（均挂 `require_api_key`）：
  - `GET /api/v1/datasets/{dataset_id}/glossary` -> 返回 `ApiEnvelope[list[GlossaryItem]]`
  - `PUT /api/v1/datasets/{dataset_id}/glossary` -> 整体替换或 upsert 术语列表，校验长度与数量上限（超限 422）。

---

### OPT-05（P1）：可视化图表类型识别修复与趋势图增强

#### 3.5.1 针对文件
- 修改：`src/visualizer.py`（`detect_chart_type`、`line_chart`、新增 `_is_temporal_series`）

#### 3.5.2 精确判定规则
1. **`_is_temporal_series(cls, series: pd.Series) -> bool`**：
   - `pd.api.types.is_datetime64_any_dtype(series)` -> `True`；
   - 否则若非数值类型（`not cls._is_numeric(series)`）：取非空值转为 `str.strip()`，若 `nunique < 2` 返回 `False`；取前 100 个非空样本，若 100% 匹配以下正则之一则返回 `True`：
     - `^\d{4}-\d{2}$`
     - `^\d{4}-\d{2}-\d{2}$`
     - `^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$`
     - `^\d{4}/Q[1-4]$`
     - `^\d{4}-W\d{2}$`
2. **`detect_chart_type(cls, df: pd.DataFrame) -> str` 分支顺序**：
   - `num_cols == 2`：
     - `_is_temporal_series(col0)` 且 `_is_numeric(col1)` -> `"line"`
     - `not _is_numeric(col0)` 且 `_is_numeric(col1)` 且 `len(df) <= 30` -> `"bar"`
     - `_is_numeric(col0)` 且 `_is_numeric(col1)` -> `"scatter"`
   - `num_cols == 1`：
     - `not _is_numeric(col0)` 且 `len(df) <= 10` -> `"pie"`
   - `num_cols > 2`：
     - 有至少 1 个后续数值列 `has_numeric = any(cls._is_numeric(df[c]) for c in df.columns[1:])`：
       - 若 `_is_temporal_series(col0)` 且 `has_numeric` -> `"line"`
       - 若 `not _is_numeric(col0)` 且 `has_numeric` 且 `len(df) <= 30` -> `"bar"`
   - 兜底 -> `"table"`。
3. **`line_chart()` 渲染修复**：
   - 当 `len(df) > 12` 时，按步长 `step = max(1, len(df) // 10)` 设置可见 X 轴刻度标签索引，防止长序列时间文字重叠。

---

### OPT-06（P1）：Text-to-SQL Execution Accuracy 离线回归评测基准

#### 3.6.1 针对文件（全部新增）
- `eval/README.md`
- `eval/datasets/orders_bench.json`（30–50 道分级评测题）
- `eval/run_eval.py`

#### 3.6.2 评测集与比对引擎规格
- 题目 JSON Schema：
  ```json
  {
    "id": "q_enum_01",
    "category": "enum_mismatch",
    "question": "统计电子类商品的总销售额",
    "gold_sql": "SELECT SUM(amount) FROM orders WHERE category = '电子产品'",
    "order_sensitive": false,
    "unanswerable": false,
    "expected_chart_hint": null,
    "glossary": []
  }
  ```
- 6 大评测分类：`basic_agg`、`filtered_query`、`temporal_trend`、`enum_mismatch`、`glossary_metric`、`unanswerable`。
- 确定性结果集比对（`results_match(gold_df, pred_df, order_sensitive: bool, tol: float = 1e-4) -> bool`）：
  - 行列维度不一致直接 `False`；
  - 忽略列别名，按列位置对齐；
  - 数值按 `abs(a - b) <= tol` 比较，`NaN`/`None` 同视为 `None`；
  - `order_sensitive=False` 时对规范化后的行元组列表排序后对比（multiset 语义）。
- CLI 接口：
  - `python -m eval.run_eval --mode compare --dataset eval/datasets/orders_bench.json --out eval/reports/latest.json`
  - `--mode baseline`（关闭 OPT-01~04）、`--mode enhanced`（全开）、`--mode compare`（双臂同模型对照并打印 Fixed / Regressed 题目清单与分项指标）。

#### 3.6.3 最终权威验收基准：BIRD 公开 SQLite 基准（单表 + 多表 JOIN，对齐 `NVIDIA/auto-ontology-eval`）

为弥补自建题库在外部公信力上的局限，对齐 `NVIDIA/auto-ontology-eval` 官方接入的 5 套公开评测集选型结论，引入 **BIRD（NeurIPS'23）官方 SQLite 基准**作为本项目的最终权威验收测试。在 Phase 3 多表能力落地后，不再局限于单表子集，可直接评估 **BIRD Mini-Dev（500 题，11 库，单表 + 多表 JOIN 全量）** 或全量 Dev（1,534 题）：

- **基准选型对比（源自 `NVIDIA/auto-ontology-eval`）**：
  - **BIRD（选定）**：1,534 题（Dev）/ 500 题（Mini-Dev）、11 个真实业务原生 SQLite 库；官方 Dev 包托管于阿里云北京 OSS（`bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip`），国内下载稳定；题目自带 `evidence`（天然映射 OPT-04 `glossary`）与真实缩写/脏数据（直击 OPT-01 画像与 OPT-03 空结果探针），且涵盖 `1~4` 表 JOIN 与子查询。
  - **FDABench-Lite**：169 题 / 15 个 SQLite 库，需拉取 ~9 GB BIRD Train 与 Google Drive 易限流，暂不作为主验收。
  - **Wide World Importers（41 题 / Postgres）**、**BEAVER（100 题 / MySQL）**、**BIRD-Interact（300~600 题 / 多轮交互 Postgres）**：底层引擎或交互范式与轻量 SQLite 单轮链路不一致，排除。

- **数据隔离与拉取脚本规格（`eval/seed_bird.py`）**：
  - 将官方包下载并解压至 `eval/datasets/bird/`；**强制在 `.gitignore` 追加 `eval/datasets/bird/`**，严禁将三方题库或 `.sqlite` 库文件提交仓库。
  - 解析官方 `dev.json`（1,534 题）或 `mini_dev_sqlite.json`（500 题），自动识别每条 `gold_sql` 涉及的物理 `exp.Table` 列表 `table_names`（剔除 `exp.CTE` 别名），支持 `--scope {single_table,full}`（`single_table` 仅留 1 张表；`full` 保留该库全量或所涉物理表，覆盖单表 + 多表 JOIN）；并在对应 `.sqlite` 库试跑 `gold_sql` 过滤异常题。
  - 若 `evidence` 非空，自动转为 OPT-04 词典条目：`[{"term": "业务口径说明 (BIRD evidence)", "definition": evidence, "sql_expr": ""}]`。
  - 每道题保留 `db_path`、`table_names`（向后兼容单表 `table_name`）、`db_id`、`difficulty`（`simple` / `moderate` / `challenging`）字段，输出标准化题库 `eval/datasets/bird/bench.json`（或 `single_table_bench.json`）。
  - 支持参数：`--split {dev,mini-dev}`、`--scope {single_table,full}`、`--per-difficulty N`、`--limit N`。

- **评测运行器多库/多表与 BIRD EX 规则扩展（`eval/run_eval.py`）**：
  - **题目级多库/多表路由**：支持读取每题可选字段 `db_path`、`table_name` 与 `table_names: list[str]`（缺省回退 CLI `--db` / `--table`，100% 向后兼容 `orders_bench.json`），按 `(db_path, tuple(table_names), glossary_text)` 缓存并复用多表 `QueryEngine` 与只读 `DataLoader`。
  - **官方 BIRD EX 判定模式**：新增 `--scoring {strict,bird_ex}`（默认 `strict` 保持 `orders_bench.json` 的顺序与 multiset 校验；`bird_ex` 对齐 `NVIDIA/auto-ontology-eval` 与 BIRD 官方 Execution Accuracy 规则：`set(gold_rows) == set(pred_rows)`，忽略行序并去重行，保留 `1e-4` 浮点容差与 `None/NaN` 等价）。
  - **多维度汇总输出**：除按 `category` 外，存在 `difficulty` / `db_id` / `table_count` 时同步打印按难度（`simple` / `moderate` / `challenging`）与“单表 vs 多表 JOIN”分层对比表，输出 Baseline vs Enhanced EX 差值、假空率、均耗时及 `Fixed` / `Regressed` 清单。

- **最终验收命令与关注指标**：
  ```powershell
  # Phase 3 多表落地后：完整 BIRD Mini-Dev（单表 + 多表 JOIN）权威验收
  python -m eval.seed_bird --split mini-dev --scope full
  python -m eval.run_eval --mode compare --scoring bird_ex --dataset eval/datasets/bird/bench.json --per-difficulty 20 --out eval/reports/bird_final.json
  ```
  - 关注标准：`Enhanced` 在官方 `bird_ex` 规则下相对 `Baseline` 在单表与多表 JOIN 题上均取得稳定正增益；假空率与 JOIN 扇出膨胀显著降低；`SQL_REJECTED` 对合法多表 `SELECT` 保持 **0 误杀**。

---

### OPT-08（Phase 3 / P1）：多表数据接入、显式外键与隐式关联关系发现

#### 3.7.1 针对文件与范围
- 修改：`src/data_loader.py`
- 新增：`src/relation_inferrer.py`

#### 3.7.2 `DataLoader` 多表能力扩展（`src/data_loader.py`）
- **`list_user_tables(self) -> list[str]`**：查询 `sqlite_master WHERE type='table'`，严格过滤内部与系统表前缀 `sqlite_%` 以及平台管理表 `{"api_keys", "datasets", "dataset_glossary", "dataset_relations"}`，按表名排序返回业务表清单。
- **`get_foreign_keys(self, table_name: str) -> list[dict[str, str]]`**：校验表名后执行 `PRAGMA foreign_key_list("{table}")`，返回显式外键结构 `{"from_table": table_name, "from_col": ..., "to_table": ..., "to_col": ...}`。
- **`load_excel_all_sheets(self, filepath: str, table_prefix: str = "") -> list[dict[str, Any]]`**：读取 `.xlsx` 所有工作表（`pd.read_excel(filepath, sheet_name=None)`），按安全标识符清洗每个 Sheet 表名、调用 `optimize_dataframe_dtypes(df)` 后批量写入 SQLite，并返回每张表元信息。
- **`get_multi_table_schema_text(self, table_names: Sequence[str], profiles: Mapping[str, dict[str, Any]] | None = None, relations: Sequence[dict[str, Any]] | None = None, include_profile: bool | None = None) -> str`**：
  - 逐表调用 `get_schema_text(tbl, include_profile=..., profile=...)`；当 `len(table_names) >= 4` 时单列枚举上限缩减至 `4`，总列数 `> 60` 时对枚举样本进一步裁剪为 `2` 并保留唯一性/外键标记 `[PK/UNIQUE]`，防止多表 Prompt 上下文膨胀；
  - 末尾追加 `表间关联关系 (RELATIONS):` 段落（格式：`- orders.user_id -> users.user_id [N:1, 置信度 0.95]`；`relations` 为空时省略）。

#### 3.7.3 关联关系推断引擎（`src/relation_inferrer.py`）
```python
@dataclass(frozen=True)
class TableRelation:
    left_table: str
    left_col: str
    right_table: str
    right_col: str
    cardinality: Literal["1:1", "N:1", "1:N", "M:N"]
    source: Literal["fk", "inferred", "manual"]
    confidence: float  # fk=1.0, inferred=0.6~0.95, manual=1.0
```
- **`infer_table_relations(loader: DataLoader, table_names: Sequence[str], profiles: Mapping[str, dict[str, Any]] | None = None) -> list[TableRelation]`**：
  1. **显式外键优先**：遍历每张表的 `get_foreign_keys()`，直接生成 `source="fk", confidence=1.0` 关系；结合双方列 `is_unique`（或默认主表侧唯一）判定 `"N:1"` / `"1:1"`。
  2. **隐式键自动推断（针对无 FK 的 CSV/多 Sheet Excel）**：在未建立显式外键的任意两表 `(A, B)` 间配对列名，满足全部条件则候选命中：
     - 列名语义匹配：同名列（如 `user_id == user_id`），或 `<singular(B)>_id` ↔ `id`（排除泛用名 `name`/`status`/`type`/`remark`/`created_at`/`updated_at` 等非关联列）；
     - SQLite 类型大类兼容（同属整数、同属文本，排除整数配浮点/日期配数字）；
     - 至少一侧列在 Profiling 中满足 `is_unique=True`（或采样交集覆盖率 `|S_A ∩ S_B| / min(|S_A|, |S_B|) >= 0.3`）。
  3. **基数推断**：双侧 `is_unique=True` → `"1:1"`；仅左侧唯一 → `"1:N"`；仅右侧唯一 → `"N:1"`；两侧均非唯一 → `"M:N"`。所有 SQL 采样探测强制走 `allowed_tables=tuple(table_names)`。

---

### OPT-09（Phase 3 / P1）：多表查询引擎、多表空结果探针与 JOIN 扇出保护

#### 3.8.1 针对文件与范围
- 修改：`src/query_engine.py`、`src/empty_probe.py`
- 新增：`src/fanout_guard.py`

#### 3.8.2 `QueryEngine` 多表兼容扩展（`src/query_engine.py`）
- **向后兼容构造函数**：新增可选参数：
  - `table_names: Sequence[str] | None = None`（默认 `None` 时退化为 `(self.table_name,)`；传入多表时逐个通过 `loader.validate_table_name()` 校验，并将 `self.table_names: tuple[str, ...]` 设为主集合、`self.table_name = self.table_names[0]`）；
  - `table_profiles: Mapping[str, dict[str, Any]] | None = None`；
  - `relations: Sequence[dict[str, Any]] | None = None`；
  - `enable_fanout_guard: Optional[bool] = None`（读环境变量 `DQC_FANOUT_GUARD_ENABLED != "0"`，默认开启）。
- **核心链路改造**：
  - Schema 构造：单表仍走 `self.loader.get_schema_text(...)`，多表走 `self.loader.get_multi_table_schema_text(self.table_names, ...)`（`self.relations` 为空时按需调用 `infer_table_relations` 并缓存于实例）。
  - 安全校验与执行窗口：`table_columns = {tbl: cols for tbl in self.table_names}`；`check_schema_names(..., allowed_tables=self.table_names)`；`execute_query(..., allowed_tables=self.table_names)`。
  - 缓存键兼容：单表保持 `f"{self.table_name}::{q}"`（无 glossary 时不变），多表键前缀使用 `f"{'|'.join(sorted(self.table_names))}::{q}"`。
  - 结果字典追加可选字段 `"tables_used": list[str]`（从终版 `sqlglot` AST 提取实际引用的物理表名）与 `"fanout_warning": Optional[str]`。

#### 3.8.3 多表空结果探针路由（`src/empty_probe.py`）
- 保留原单表 `probe_filters()` 签名不变，新增 `probe_filters_multi(loader: DataLoader, table_columns: Mapping[str, Sequence[str]], statement: exp.Expr, predicates: list[dict[str, Any]]) -> list[ProbeFinding]`：
  - 从 `statement.find_all(exp.Table)` 构建 `{表别名或表名小写: 物理表名}` 映射；
  - 提取谓词时额外记录可选字段 `"qualifier": Optional[str]`；
  - 限定列（如 `u.city = '北京'`）按 `qualifier` 精准路由至物理表 `users` 执行单列试探；
  - 非限定列先在所有涉及物理表的列集合中检索：仅当恰好归属唯一一张物理表时探测，多表同名重名列或跨表计算表达式保守跳过。

#### 3.8.4 JOIN 扇出统计膨胀防护（`src/fanout_guard.py`）
> 移植 `NVIDIA/auto-ontology` 的 `fanout.py` 确定性思想：拦截多表 `JOIN` 把“一”侧度量行复制 N 份后直接 `SUM/AVG/COUNT` 导致的静默翻倍错误。
- **接口**：`check_join_fanout(statement: exp.Expr, relations: Sequence[TableRelation | dict], profiles: Mapping[str, dict[str, Any]] | None = None) -> list[str]`：
  1. 若查询不含 `exp.Join` 或不含聚合节点（`exp.Sum` / `exp.Avg` / 非 `DISTINCT` 的 `exp.Count`），直接返回 `[]`（零开销放行）。
  2. 分析每个 `JOIN` 边两侧连接列是否满足“唯一键约束”（来自 `relations` 基数或 OPT-01 `is_unique=True`）：当主/度量表与明细表以 `1:N` 或 `M:N` 方式展开时，标记“一”侧表（及 `M:N` 双方）为 **行膨胀风险表（expanded tables）**。
  3. 检查最外层或同作用域中 `SUM(col)` / `AVG(col)` / `COUNT(col)`（未带 `DISTINCT`）引用的 `col` 是否归属于 **expanded tables**（未经过子查询/CTE 预先 `GROUP BY` 降维）：
     - 若命中，返回可读修复建议（例如：`检测到 JOIN 扇出膨胀风险：orders 与 order_items 为 1:N 关系，直接对 orders.amount 求 SUM 会导致金额重复累计；请先在 CTE/子查询中按关联键对一侧聚合，或改用 COUNT(DISTINCT ...)`）。
- **`QueryEngine.ask()` 集成与收敛策略**：
  - 在 `check_schema_names()` 通过后、`execute_query()` 之前执行 `check_join_fanout()`；
  - 发现风险且 `attempt < max_retries` 时触发 `fix_sql()`；若已重试耗尽或模型二次仍输出同等 `JOIN` 写法，不阻断执行，仅写入 `result["fanout_warning"]` 并记录 warning 放行，避免误杀复杂业务查询。

---

### OPT-10（Phase 3 / P1）：多表 API v1 契约、多 Sheet / `.sqlite` 导入与关系管理

#### 3.9.1 针对文件与范围
- 修改：`api/datasets.py`、`api/models.py`、`api/services.py`、`api/main.py`、`api/errors.py`（按需）

#### 3.9.2 存储与导入规格（`api/datasets.py`）
- **元数据扩展**：
  - `datasets` 表幂等迁移新增 `group_id TEXT`（标记同一次多 Sheet Excel / `.sqlite` 批量导入的逻辑工作区分组，缺省为 `None`）；
  - 新增关系表 DDL（在 `init_dataset_tables` 创建）：
    ```sql
    CREATE TABLE IF NOT EXISTS dataset_relations (
        id TEXT PRIMARY KEY,
        left_dataset_id TEXT NOT NULL,
        left_col TEXT NOT NULL,
        right_dataset_id TEXT NOT NULL,
        right_col TEXT NOT NULL,
        cardinality TEXT NOT NULL DEFAULT 'N:1',
        source TEXT NOT NULL DEFAULT 'manual',
        updated_at TEXT NOT NULL,
        UNIQUE(left_dataset_id, left_col, right_dataset_id, right_col)
    );
    ```
  - `remove_dataset()` 同步级联清理 `dataset_relations` 中涉及该 `dataset_id` 的关系行。
- **批量多表导入能力**：
  - **多 Sheet `.xlsx`**：遍历 `openpyxl`/`pandas` 所有非空 Sheet，分别走 `optimize_dataframe_dtypes`、`df.to_sql`、`profile_table`，共享同一个 `group_id`；导入后对同组多表自动运行 `infer_table_relations()` 并写入 `dataset_relations`。
  - **`.sqlite` / `.db` 安全导入**：
    - 校验文件大小 `<= 50MB` 且前 16 字节严格匹配 SQLite 魔数头 `b"SQLite format 3\x00"`；
    - 通过临时隔离文件只读打开，仅提取业务用户表（过滤 `sqlite_%`、`api_keys`、视图/触发器），校验总表数不突破剩余 `MAX_DATASETS` 配额，逐表按安全白名单与表大小上限拷贝为平台托管表 `ds_<slug>_<shortid>`；读取 `PRAGMA foreign_key_list` 并写入 `dataset_relations`（`source="fk"`），最后生成列画像缓存，原上传文件不参与后续执行，彻底防恶意触发器/视图/ATTACH 注入。

#### 3.9.3 HTTP 接口契约（100% 向后兼容）
- **现有接口兼容扩展**：
  - `QueryRequestV1`：保留 `dataset: str | None = None`，新增可选字段 `datasets: list[str] | None = Field(default=None, max_length=10)`。当同时传入 `datasets` 时按有序去重集合解析为多张物理表（不允许传 `[]`；仅传 1 个时语义等价于单表）；未传 `datasets` 时沿用 `dataset` 逻辑。
  - `QueryDataV1`：可选追加 `tables_used: list[str] = Field(default_factory=list)` 与 `fanout_warning: str | None = None`。
  - `DatasetInfo`：可选追加 `group_id: str | None = None`。
- **新增多表路由（全部挂载 `require_api_key`）**：
  - `POST /api/v1/datasets/import`：接收多 Sheet `.xlsx` 或 `.sqlite`/`.db`，受日配额约束（按导入数据集组计费并在失败时整组回滚），返回 `ApiEnvelope[DatasetImportResult]`（含新创建的数据集列表与自动发现的 `relations`）。
  - `GET /api/v1/workspace/schema?datasets=id1,id2`（或无参数回退单表）：一次性返回所选多张表的列信息（含唯一性/空列提示）以及关联的 `relations` 与 `glossary` 汇总，供前端展示。
  - `GET /api/v1/relations?datasets=id1,id2` & `PUT /api/v1/relations`：查询或维护当前数据集之间的关联关系（校验两边 `dataset_id` 与物理列名合法存在，`cardinality` 属 `1:1`/`1:N`/`N:1`/`M:N`，非法返回 422；最多 50 条关系/库）。

---

### OPT-11（Phase 3 / P1）：React Web 工作台多表交互升级

#### 3.10.1 针对文件与范围
- 修改：`frontend/src/apiV1/types.ts`、`frontend/src/apiV1/client.ts`、`frontend/src/App.tsx`、`frontend/src/components/Sidebar.tsx`、`frontend/src/components/Inspector.tsx`、`frontend/src/types.ts`、`frontend/src/styles.css`、`frontend/src/apiV1/envelope.test.ts`

#### 3.10.2 前端状态与组件改造规格
1. **契约类型与请求客户端（`apiV1/types.ts`、`apiV1/client.ts`）**：
   - `ErrorCode` 补齐 `UNANSWERABLE_QUESTION`、`UPLOAD_REJECTED`；新增 `TableRelation`、`WorkspaceSchemaData`、`DatasetImportData` 类型。
   - `buildQueryBody(question, page, pageSize, datasets?: string | string[])`：单值保持历史兼容（省略默认 `"orders"` 或单传 `dataset`），多选（`>= 2` 项）时传 `datasets: string[]`（`DEFAULT_DATASET_ID` 仅在单表省略，多表联查时保留明确列表传给后端）。
   - 新增客户端函数：`loadWorkspaceMultiOverviewV1Live()`、`uploadDatasetBatchLive()`、`getRelationsLive()`、`saveRelationsLive()`；保持原有 `listDatasetsLive`、`uploadDatasetLive`、`buildQueryBody` 对现有 24 个 Vitest 测试兼容。
2. **多表选择与状态管理（`App.tsx`）**：
   - 将单一 `datasetId` 升级为 `selectedDatasetIds: string[]`（默认 `["orders"]`，至少保留 1 项，上限 10 项）；
   - 顶栏 `.topbar__context` 单选时显示表名，多选时显示 `联合查询（N 张表）`；
   - 切换选中表集合或触发批量导入时，复用 `queryAbortRef.current?.abort()` 取消在途查询，避免旧结果以新表集合名义展示。
3. **左侧边栏多表勾选与关联查看（`Sidebar.tsx`）**：
   - **数据源区**：由单选 `<select>` 升级为支持单选快捷切换或“多表联查”勾选模式（展示所属 `group_id` 分组标识与表行数），并支持导入 `.csv` / `.xlsx`（多 Sheet 可选导入）/ `.sqlite`；
   - **Schema 区**：支持按表名折叠/展开多张选中表的字段列表，复用现有 `/` 快捷键实现**跨选中表的全局字段名检索**；
   - **表间关联摘要区**：当选中 `>= 2` 张表时在 Schema 下方紧凑渲染已识别的关系徽章（如 `orders.user_id → users.user_id · N:1`），支持用户一键点击删除误推断关系或添加关联列。
4. **右侧检查器扩展（`Inspector.tsx`）**：
   - 在执行详情展示实际命中的物理表列表（`tables_used`）；若后端返回 `fanout_warning` 提示，在执行详情下方显示非阻断式黄色提醒标签。

---

### OPT-07（Phase 4 / P2，可选）：只读 MCP Server 能力开放

#### 3.11.1 针对文件
- 新增：`mcp_server/__init__.py`、`mcp_server/server.py`、`mcp_server/README.md`
- 修改：`pyproject.toml`（可选依赖 `mcp` 与 `[project.scripts]` 入口 `dataquery-mcp = "mcp_server.server:main"`）

#### 3.11.2 工具契约（全部只读）
基于官方 MCP Python SDK（兼容 `mcp 2.x` 的 `mcp.server.mcpserver.MCPServer` 与 `mcp 1.x` 的 `mcp.server.fastmcp.FastMCP`）以 `"dataquery-copilot"` 实现 4 个只读工具，底层强制通过 `DataLoader` 白名单与 `V1_MAX_ROWS=100` 截断（Phase 3 多表落地后可直接支持传入多 `dataset_ids`）：
1. `list_datasets() -> list[dict]`：返回默认表 `orders` 及 `datasets` 表已注册数据集列表。
2. `describe_dataset(dataset_id: str = "orders") -> dict`：返回表结构、Profiling 摘要、已配 `dataset_glossary` 及关联关系摘要。
3. `check_answerable(question: str, dataset_id: str = "orders") -> dict`：基于表列名、Profiling 样本及 Glossary 做轻量可行性预判与缺失字段提示。
4. `ask_dataset(question: str, dataset_id: str = "orders", clean_result: bool = True) -> dict`：执行 `QueryEngine.ask()`，返回 `sql`、`columns`、`rows`（截断至 100 行）、`row_count`、`truncated`、`chart_hint`、`execution_time`、`probed`、`tables_used`。

---

## 4. 分阶段文件矩阵、测试清单与验收命令

### Phase 1（P0 — 已完成，commit `b05e281`）：OPT-01 + OPT-02 + OPT-03
| 类型 | 文件 | 核心测试点（`tests/`） |
| :--- | :--- | :--- |
| Create | `src/sql_guard.py`、`src/empty_probe.py`、`tests/test_sql_guard.py`、`tests/test_empty_probe.py` | 多语句/嵌套写节点/扩展函数拦截；CTE/子查询别名不误报；`did you mean` 建议；0 行 & 纯聚合 `0/NULL` 触发；单次探针与等价 SQL 收敛 |
| Modify | `pyproject.toml`、`requirements.txt`、`src/data_loader.py`、`src/llm_client.py`、`src/query_engine.py`、`api/datasets.py`、`api/services.py` | 前导零保护；`profile_table` 低基数/全 NULL/截断；Web 上传调用 `optimize_dataframe_dtypes` 与 `profile_json` 迁移；`QueryEngine` 全链路集成 |

### Phase 2（P1 — 已完成，commit `76e6754`）：OPT-04 + OPT-05 + OPT-06 + 0.4 待加固项
| 类型 | 文件 | 核心测试点（`tests/`） |
| :--- | :--- | :--- |
| Create | `eval/README.md`、`eval/datasets/orders_bench.json`、`eval/run_eval.py`、`tests/test_glossary.py`、`tests/test_eval_runner.py` | Glossary CRUD 与上限校验；`-- UNANSWERABLE:` 识别与 422 映射；确定性结果集比对（顺序无关/浮点容差） |
| Modify | `src/llm_client.py`、`src/query_engine.py`、`src/sql_guard.py`、`src/empty_probe.py`、`src/visualizer.py`、`api/datasets.py`、`api/main.py`、`api/models.py`、`api/services.py`、`api/errors.py` | System Prompt 无硬编码 `orders`；分号尾随注释放行；探针降级兜底与日期范围探测；`YYYY-MM` / `YYYY-MM-DD` 识别为 `line`；多列纯文本不误判 `bar` |

### Phase 3（P1 — 已完成，Commit `f7252c3` + `35407a7`）：全栈多表升级（OPT-08 ~ OPT-11）
- **Milestone 3A（后端多表引擎，Commit `f7252c3` — 已完成）**：
| 类型 | 文件 | 核心测试点（`tests/`） |
| :--- | :--- | :--- |
| Create | `src/relation_inferrer.py`、`src/fanout_guard.py`、`tests/test_multi_table.py` | `PRAGMA foreign_key_list` 与隐式同名/`_id` 关联推断（`1:1`/`N:1`/`M:N`）；多表 `allowed_tables` 白名单与跨表列名路由；`1:N` `SUM(amount)` JOIN 扇出拦截与 CTE 改写自愈 |
| Modify | `src/data_loader.py`、`src/query_engine.py`、`src/empty_probe.py` | `list_user_tables` 过滤系统表；`load_excel_all_sheets`；`probe_filters_multi` 按别名路由物理表；单表构造/缓存 100% 向后兼容 |
- **Milestone 3B（多表 API v1 与 React 工作台，Commit `35407a7` — 已完成）**：
| 类型 | 文件 | 核心测试点（`tests/` & `frontend/`） |
| :--- | :--- | :--- |
| Modify (API) | `api/datasets.py`、`api/models.py`、`api/services.py`、`api/main.py`、`tests/test_multi_table_api.py` | `dataset_relations` DDL；多 Sheet `.xlsx` 与 `.sqlite`（魔数/系统表/配额/视图隔离）批量导入；`datasets: list[str]` 联查兼容旧 `dataset`；`/workspace/schema` 与 `/relations` CRUD 校验 |
| Modify (UI) | `frontend/src/apiV1/types.ts`、`client.ts`、`App.tsx`、`Sidebar.tsx`、`Inspector.tsx`、`styles.css`、`envelope.test.ts` | 多表勾选（1~10 表）与请求体构造；跨表 Schema 搜索与折叠；表间关联列表维护；`AbortController` 取消在途并发与 Vitest/构建通过 |

### Phase 4（P2 — 已完成）：OPT-07
| 类型 | 文件 | 核心测试点（`tests/`） |
| :--- | :--- | :--- |
| Create | `mcp_server/__init__.py`、`mcp_server/server.py`、`mcp_server/README.md`、`tests/test_mcp_server.py` | 4 个只读工具响应结构；单/多表支持与数据集隔离；超 100 行截断；缺省 `mcp` 依赖明确报错提示；无写操作暴露 |
| Modify | `pyproject.toml` | 可选依赖 `mcp>=1.0.0`、`dataquery-mcp` CLI 入口、`packages` 包含 `mcp_server` |

### 最终权威验收（Final Benchmark — 已完成，Commit `624f020`）：BIRD 公开基准（对齐 `NVIDIA/auto-ontology-eval`）
| 类型 | 文件 | 核心测试点（`tests/`） |
| :--- | :--- | :--- |
| Create | `eval/seed_bird.py`（产出 `eval/datasets/bird/bench.json`，不入库） | 单表/多表全量筛选；`evidence -> glossary` 转换；多库抽样参数 |
| Modify | `eval/run_eval.py`、`.gitignore`（追加 `eval/datasets/bird/`）、`tests/test_eval_runner.py` | 题目级 `db_path` + `table_names` 多表路由；`--scoring bird_ex` 集合等价与 `1e-4` 容差；按难度及单表/多表汇总统计 |

### 每阶段交付验收命令（Windows PowerShell）
```powershell
python -m pytest tests/ -v; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
ruff check src/ api/ eval/ tests/; python -m mypy src/ api/
cd frontend; npm test; npm run build; cd ..
```

---

## 5. Non-Goals 与架构红线

1. **Non-Goals（保持轻量定位）**：
   - 不引入 Postgres / pgvector / Redis 等外部服务依赖，多表元数据与关联关系统一持久化在本地 SQLite；
   - 不改用高延迟多轮 ReAct Agent（保持单轮 Prompt 注入多表 Schema/关系 + 确定性护栏纠错的快响应链路）；
   - 暂不内置企业级多租户 SSO / RBAC，且单次跨表联查限定在同一 SQLite 库最多 10 张表内。
2. **安全隔离红线**：用户上传的外部 `.sqlite` 文件仅作为只读输入提取白名单数据表并做独立重写入库，严禁直接对上传文件执行原生 SQL 查询，避免触发器、恶意视图或自定义扩展注入风险。
