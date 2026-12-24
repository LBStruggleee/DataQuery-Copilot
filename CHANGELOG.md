# Changelog

本文件记录面向部署与仓库卫生的变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [Unreleased]

### 2026-12-24 · Phase 5–7 收口、OPT-16 加固、告警清零与 E2E 修复

#### 新增

- **Phase 5 语义与证据溯源（`OPT-12`~`OPT-14`）**：新增本地 SQLite Few-Shot 示例检索与持久化（`src/example_store.py`），升级数据集语义词表发布治理与 `api/datasets.py` 能力，在 `src/query_engine.py` / `src/llm_client.py` 与 `mcp_server/server.py` 补齐查询证据追踪（guard/probe/fanout/trace）。
- **Phase 6 持久化看板与可追溯报告引擎（`OPT-15`~`OPT-16`）**：新增 SQLite Dashboard 持久化（`src/dashboard_store.py`）与多步骤可追溯分析报告引擎（`src/report_engine.py`），支持子问题拆解、有界并发取证（`DQC_REPORT_MAX_WORKERS`，默认 3）、确定性数字证据核验、Markdown 导出与单步故障隔离。
- **Phase 7 连接器与离线评测（`OPT-17`~`OPT-18`）**：新增只读外部数据库连接器框架（`src/connectors.py`）及可选依赖配置（`pyproject.toml`）；新增报告结论一致性离线评测（`eval/report_eval.py`）与 Few-Shot 基准集（`eval/datasets/examples_bench.json`），扩展 `eval/run_eval.py` 支持对比评测。
- **Wave 2 API 与前端工作台**：`api/main.py`、`api/models.py`、`api/services.py` 新增示例、追踪、Dashboard 与 Report 等 `/api/v1/*` 接口；前端新增 `DashboardPanel.tsx`、`ReportPanel.tsx`、`ResultsPanel.tsx` 证据追踪与 `apiV1` 类型/客户端封装，并补齐 `tests/test_phase5_6_api.py` 与 `frontend/src/components/wave2.test.tsx`。
- **实测验收记录**：在 `docs/optimization_tech_spec.md` 记录 Round 7（`OPT-12` 真实 `Sage-S2.1-Flash`、`examples_bench.json` 对齐占比示例后 10/10 严格通过）、Round 8 / Round 8b 多场景报告实测（规划与综合 3/3 走 `llm` 模式、12/12 工件成功）。

#### 变更与优化

- **OPT-16 报告引擎加固与透明度提升**：支持 `DQC_REPORT_LLM_TIMEOUT`（默认 60s）、`DQC_REPORT_PLAN_MAX_TOKENS`（默认 2400）与 `DQC_REPORT_SYNTH_MAX_TOKENS`（默认 4096），显式捕获 `finish_reason="length"` 截断原因并暴露 `plan_mode` / `generation_mode` / `fallback_reason`；前端对应放宽 `REPORT_PLAN_TIMEOUT_MS=75s` 与 `REPORT_GENERATE_TIMEOUT_MS=240s`。
- **`verify_report_evidence` 中文单位与日期过滤优化（`src/report_engine.py`）**：
  - 支持 `万`/`万元`（×10,000）、`亿`/`亿元`（×100,000,000）及全角 `％` 识别与单位换算，仅在无单位纯整数时跳过小整数/年份，确保 `8.53万`/`5万` 等小额带单位声明同样受核验；
  - 严格按单位缩放匹配（不回退原始值），并收紧 `0万`/`0亿` 的零容差与四舍五入下界，防止 `125万` vs `125,000`、`12.5万` vs `12.5` 与 `row_count=1` 引起的量级误放行；
  - 修复 `_ISO_DATE_RE` 在中文紧邻边界下漏删导致 `-10`/`-12` 假阳性问题，并同步剥离中文年月区间（如 `2025年10月-12月`）与季度标记（`Q1`–`Q4`）。
- **前端 UI/UX 细节打磨**：新增时间格式化工具 `frontend/src/utils/formatTime.ts`，修复对象型 trace 事件安全渲染、右上角 toast、描边危险按钮 `.ghost-danger-btn`、侧栏省略号与连续数值类型隐藏 `唯一` 标签、Dashboard 自动刷新及 Report 自动滚动/空态文案。
- **文档与测试计数同步**：同步 `README.md`、`docs/v1_contract_proposal.md` 与 `docs/optimization_tech_spec.md` 的 Phase 5–7 能力说明及后端用例数（428）。

#### 修复

- **后端 81 条测试告警清零**：`src/data_loader.py` 增加 `_looks_like_date_series` 与显式 `ISO8601`/`mixed` 格式解析，消除 pandas `to_datetime` 推断告警；`src/visualizer.py` 对 `datetime64` 折线图采用字符串标签绘图，消除 matplotlib 日期弃用告警。
- **Playwright E2E 与前端依赖修复**：同步 `frontend/node_modules` 至 `package-lock.json`（`react@19.3.0`），补齐 `frontend/e2e/query-flow.spec.ts` 中 `/api/v1/workspace/schema` stub 并修正严格模式选择器歧义；`eval/datasets/examples_bench.json` 对齐占比精度示例。

#### 验证

- 后端全量测试：`python -m pytest tests/ -q`（428 passed，0 warnings）；`tests/test_report_engine.py` 新增中文万/亿与全角 `％`、量级错误防护（含 `0万`/`0亿`）与贴合中文日期过滤 3 条回归用例。
- 报告离线评测：`python -m eval.report_eval`（12/12，准确率 100.0%，幻觉率 0.0%，误报率 0.0%）。
- 前端（前序提交 `4980941` 已实测通过）：Vitest 49 passed、`tsc` + `vite build` 通过、`npm audit --omit=dev` 0 漏洞、Playwright E2E 14 passed。

### 2026-10-12 · 收尾修复第2轮（fix(assessment)）

#### 修复

- **CI secret-sweep 门禁恒红（独立复核 blocker）**：`No tracked .env files` 步骤的正则 `(^|/)\.env(\.|$)` 会命中被跟踪的模板文件 `.env.example` / `frontend/.env.example`（`/.env` 后跟 `.example` 的点即命中 `(\.|$)` 分支），实测 `git ls-files | grep -E '(^|/)\.env(\.|$)'` 输出这两个文件，导致该阻塞门禁在含模板文件的任何提交上恒 exit 1、掩盖真回归。改为白名单式——主匹配后接 `grep -v -E '\.example$'` 排除模板，仅拦截真实 env 文件（`.env`、`.env.local`、`.env.production` 等）；修复后实测对当前 HEAD 放行、对真实 env 文件样例全部拦截。
- **文档用例数回归（P1-12「数字=实际」状态回补，独立复核 blocker）**：收尾第1轮新增 4 个测试后未同步文档数字，README.md（目录树与完成清单两处）与 docs/v1_contract_proposal.md 仍写「245」。现同步为本批实测收集数「252」（249 + 本批新增 3 个回归测试）。

#### 新增

- 测试：`tests/test_ci_gate.py`（2 例——secret-sweep 必须放行被跟踪的 `*.example` 模板、真实 env 文件与普通文件仍被正确区分，以 Python re 模拟 `grep -E | grep -v -E` 管道并直接从 ci.yml 提取模式）；`tests/test_docs_sync.py`（1 例——README 与契约文档的后端用例数声明必须等于 `pytest --collect-only` 实测收集数，补测试时数字漂移会被门禁拦下）。全量 `python -m pytest tests/ -q` 实测 252 passed。

### 2026-10-12 · 收尾修复第1轮（fix(assessment)）

#### 修复

- **P1-04 收尾（QUERY_TIMEOUT 契约落地）**：契约 §4.2 承诺的 `QUERY_TIMEOUT | 504` 此前全仓库无一处实现——SQL 执行超时（`data_loader` 的 `query_timeout` 进度回调中断）落入通用失败路径，对客户端表现为 500/QUERY_FAILED。现 `src/query_engine.py` 的 `ask()` 单独捕获执行阶段 `TimeoutError`，立即返回结构化 `error_code: EXECUTION_TIMEOUT`（不进入 LLM 修正重试：超时每轮已耗满 `query_timeout` 预算，修正调用无法恢复且重试只会倍增延迟）；`api/services.py` 映射表新增 `EXECUTION_TIMEOUT → QUERY_TIMEOUT(504)`。同时声明既有映射决策：**LLM 调用超时映射为 503/SERVICE_UNAVAILABLE**（LLM 属外部依赖，超时归入依赖不可用语义，契约 §4.2 的 QUERY_TIMEOUT 场景限定为 SQL 执行超时）——该决策自 LLM 超时实现批次起生效，本批补记。
- **P1-17 收尾（前端测试与依赖审计进 CI）**：`.github/workflows/ci.yml` 新增三个作业——`frontend-test`（`npm test` = vitest 单测，阻塞门禁；此前前端测试只存在于本地）、`frontend-e2e`（`bash scripts/e2e_up.sh` 真实链路 Playwright：准备隔离库 → 签发测试 Key → 拉起后端 8001/前端 5173 跑全部用例，阻塞门禁）、`deps-audit`（`pip-audit -r requirements.txt -r requirements-dev.txt` + `npm audit --omit=dev`，阻塞门禁）；lint 作业追加非阻塞 mypy 类型检查步骤（`requirements-dev.txt` 新增 `mypy`，`pyproject.toml` 新增 `[tool.mypy]` 首次接入配置——存量 11 处标注问题先暴露不挡合流）。
- **pytest 升级至 >=9.0.3**：`pip-audit` 实测 `pytest 8.4.2` 存在 PYSEC-2026-1845（修复版本 9.0.3），`requirements-dev.txt` 与 `pyproject.toml` 的 dev 依赖同步收紧为 `pytest>=9.0.3,<10.0.0`；全量后端测试在 pytest 9.1.1 下 249 passed 实测通过。升级后 `pip-audit` 与 `npm audit --omit=dev` 均 0 漏洞，故 deps-audit 作业设为阻塞门禁。
- **README CI 检查描述同步**：补齐前端 vitest 单测、Playwright e2e 真实链路与依赖安全审计的表述。

#### 新增

- 测试：`tests/test_query_engine.py` 新增 `test_ask_error_code_execution_timeout_no_retry`（EXECUTION_TIMEOUT、不重试、不触发 LLM 修正）；`tests/test_api_v1.py` 新增执行超时映射参数用例、`test_execution_timeout_maps_to_contract_query_timeout`（映射表落点 QUERY_TIMEOUT(504)）、`test_v1_query_returns_504_envelope_for_execution_timeout`（端到端 504 信封），并更新 error_code 接线全集断言。全量 `python -m pytest tests/ -q` 实测 249 passed；`npx vitest run` 实测 24 passed；`bash scripts/e2e_up.sh` 实测 14 passed。

### 2026-10-12 · 文档同步批次（fix(assessment)）

#### 修复

- **P1-12**：README 用例数 66 → 245（`python -m pytest tests/ --collect-only -q` 末行实测 245 collected，全量运行 245 passed）；tests/ 目录树由 3 个文件补齐为 14 个 test_*.py + conftest.py；项目结构树同步补齐 api/（auth、datasets、errors、logjson、metrics、request_context）、scripts/（manage_keys、backup_db、e2e_up.sh、e2e_up.ps1）与 load/（soak 压测脚本）。
- **README 缓存承诺**：「查询缓存」章节保持既有准确表述（核心库默认开启，HTTP API `/api/v1/query` 固定 `enable_cache=False`，`from_cache` 恒为 `false`）；`docs/technical_doc.md` 的「无缓存机制」过时表述改为现状（核心库已内置内存 LRU 缓存，API 路径固定关闭，多 worker 不共享）。
- **README 清洗可选开关**：新增「结果清洗开关」小节——核心库 `ask(clean_result=False)` 与 HTTP API 请求体 `"clean_result": false` 均可关闭默认开启的结果清洗（对应 `src/query_engine.py:62`、`api/models.py:50`）。
- **README .xls 移除**：数据接入与数据集上传表述改为 CSV / Excel(.xlsx)（对应 `api/datasets.py` `_ALLOWED_EXTS`，P2-20 移除 .xls）。
- **README /api/health 免鉴权探针**：「访问控制」不再声称「所有 `/api/*` 接口要求 `X-API-Key`」，改为除免鉴权存活探针 `GET /api/health`（P0-01）外均需 Key。
- **README LLM 超时**：新增「LLM 超时」小节——默认 30 秒，`LLM_TIMEOUT_SECONDS` 可覆盖（对应 `src/llm_client.py:23-24`）；`docs/deployment.md` 环境变量表同步新增该变量。
- **README 上传配额与数量上限**：补充「查询与上传均计入当日配额（默认 200 次/天，成功后记账）」「数据集数量上限 50 个，超出 429」（对应 `api/main.py:355-366`、`api/datasets.py:22`）。
- **README CI 检查**：由「API/可视化 smoke test + React 构建」更新为现状——全量后端测试（`pytest tests/ -q`，P1-13）、非阻塞 ruff lint（P1-17）、前端生产构建、密钥清扫。
- **docs/e2e 启动方式**：`docs/production_plan.md` 中「只写 Windows 可跑的 `scripts/e2e_up.ps1`」的表述（含一处错字）改为 bash 版 `scripts/e2e_up.sh`（P1-15 交付）与 PowerShell 版双入口；Self-Review 段同步更正；Phase 4/5 的 `load/query_soak.js`（k6）、healthcheck 指向 `/api/v1/health`、技术栈含 k6 等过时表述改为现状（`load/soak.py`、免鉴权 `/api/health`）。
- **docs/frontend_showcase_plan.md**：「首版 API 契约」章节补充现状说明——v0 路由已下线，现行接口为 `/api/v1/*`（除免鉴权探针 `GET /api/health` 外均需 `X-API-Key`），查询响应含分页字段且 `from_cache` 恒为 `false`。
- **docs/v1_contract_proposal.md**：验收标准中「现有 66 个后端用例」同步为 245。
- **docs/technical_doc.md** 其余过时表述：安全校验补充多语句拒绝与表白名单兜底（P1-09/P2-32）；LLM 客户端补 SDK 内建重试；数据接入层补 `execute_query` 资源边界（行数上限 / 执行超时 / 表白名单）；「后续优化方向」勾选已交付项（查询缓存、SQL 自动重试、批量查询 CLI、Web 界面）。

#### 说明

- 本批为纯文档变更，未改动任何代码，按仓库纪律免测试更新；测试数字以 `python -m pytest tests/ --collect-only -q` 实测为准。

### 2026-10-12 · 部署与仓库卫生批次（fix(assessment)）

#### 修复

- **P0-01**：新增免鉴权轻量存活探针 `GET /api/health`（`api/main.py`，`include_in_schema=False`，不挂 `require_api_key`，只回报进程与库文件状态）；`render.yaml` 的 `healthCheckPath` 经核对原本已指向 `/api/health`，路由补齐后即生效；`Dockerfile.api` 的 `HEALTHCHECK` 由探测 `/docs` 改为探测 `/api/health`（P2-44 顺带：探针读取 `PORT` 环境变量，避免与启动命令端口失配）。
- **P1-13**：CI 后端作业由 2 个冒烟测试文件改为全量 `pytest tests/ -q`。
- **P1-16**：修正 `docs/deployment.md` 部署验收命令——`/api/schema`、`/api/quality` 等不存在的路由改为 `/api/v1/*` 并补 `X-API-Key` 请求头说明。
- **P1-17**：CI 新增非阻塞（`continue-on-error`）ruff lint 作业；`requirements-dev.txt` 增加 `ruff`；新增 `.github/dependabot.yml`（pip / npm / github-actions，每周）。
- **P1-18**：`.gitignore` 增加 `.idea/`，并 `git rm -r --cached .idea` 移除 7 个被跟踪的 IDE 本地配置文件（本地文件保留）。
- **P1-19**：`scripts/backup_db.py` 由 `shutil.copy` 改为 SQLite 在线备份 API（`conn.backup()`），备份前执行 `PRAGMA wal_checkpoint(TRUNCATE)`，消除 WAL 模式在线库的撕裂快照风险。
- **P1-20**：`render.yaml` 为 API 服务挂载 1GB 持久磁盘（`/var/data`），`DB_PATH` 指向挂载点；应用 lifespan 启动时若 `DB_PATH` 无库文件，自动把构建期示例库 `data/query.db` 播种过去（`api/main.py: ensure_database`）；构建命令显式固定示例库生成在 `data/query.db`。
- **P2-16**：应用启动时检测 `WEB_CONCURRENCY>1` 并打 warning 日志（限流/配额/指标为单进程内存态，多 worker 属误配）。
- **P2-31**：支持 `DQC_DISABLE_DOCS=1` 关闭 `/docs`、`/redoc`、`/openapi.json`（`api/main.py`）；生产镜像默认开启该开关，Render Blueprint 同步设置；健康探针不受影响。
- **P2-43**：`.dockerignore` 追加 `tests/`、`load/`、`docs/`，测试与压测文档不再进入生产镜像。
- **P2-45**：CI 增加 `concurrency`（按 workflow+ref 分组，取消同分支旧 run）。
- **P2-46**：CI 的 `setup-python` 启用 `cache: pip` 依赖缓存。
- **P2-47**：修正 `docs/production_checklist.md` 步骤顺序——先冒烟免鉴权 `/api/health`，再签发管理 Key，之后才能带 Key 冒烟 `/api/v1/health`；uptime 监控目标改为免鉴权 `/api/health`。
- **P2-48**：`docs/deployment.md` 新增「备份与恢复」章节：备份命令、crontab / systemd timer / Render Cron Job 样例、每月恢复演练步骤。

#### 新增

- `CHANGELOG.md`（本文件）。
- `.env.example` 补充 `DQC_JSON_LOGS`、`DQC_DISABLE_DOCS` 变量说明。
- 测试：`tests/test_ops_health.py`（探针 / docs 开关 / worker 告警 / 播种）、`tests/test_backup_db.py`（在线备份一致性 / 保留轮换），并更新 `tests/test_api_v1.py` 中 `/api/health` 相关断言。

#### 延后（本批不修）

- **P2-42**：基础镜像未固定 digest、依赖无锁文件——需查询 registry 确定固定 digest 并生成 lock，另行处理。
- **LICENSE**（P2-49 的一部分）：许可证选择为法律决策，需项目所有者确认后再补。
