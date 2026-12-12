# Text-to-SQL Execution Accuracy 离线评测（OPT-06）

`eval/` 目录独立于日常快速单元测试 `tests/`，用于在真实 SQLite 库与真实大模型 API 下量化衡量 Text-to-SQL 改动带来的准确率、假空率、图表识别率与耗时变化。

## 题库结构

默认题库 [`orders_bench.json`](./datasets/orders_bench.json) 包含 **36** 道分层题目（6 大分类各 6 题）：

| 分类 | 说明 |
| :--- | :--- |
| `basic_agg` | 基础计数、求和、分组排序、Top-N |
| `filtered_query` | 多条件时间/状态/复购过滤及合理 0 行边界 |
| `temporal_trend` | 月度/日度趋势及图表类型检测（`expected_chart_hint = "line"`） |
| `enum_mismatch` | 口语简称与真实存储值不一致（如“食品”→`'食品饮料'`、“平板电脑”→`'平板'`） |
| `glossary_metric` | 依赖 `dataset_glossary` 业务口径的指标计算（如“有效订单总GMV”、“高价值大单”） |
| `unanswerable` | 缺失字段的不可回答边界（期望返回 `UNANSWERABLE_QUESTION`） |

## 运行方式

在配置好 `.env`（`LLM_API_KEY`、`LLM_BASE_URL`、`MODEL_NAME`）与本地 `data/query.db` 后运行：

```powershell
# 全量双臂对照（baseline vs enhanced）
python -m eval.run_eval --mode compare --dataset eval/datasets/orders_bench.json --out eval/reports/latest.json

# 按分类快速抽测（每类前 2 题，共 12 题）
python -m eval.run_eval --mode compare --model Sage-S2.1-Flash --per-category 2 --out eval/reports/quick.json

# BIRD 公开 SQLite 权威基准（单表 + 多表 JOIN，数据存放在 gitignore 的 eval/datasets/bird/）
python -m eval.seed_bird --split dev --scope full --out eval/datasets/bird/bench.json
python -m eval.run_eval --mode compare --scoring bird_ex --model Sage-S2.1-Flash --dataset eval/datasets/bird/bench.json --per-difficulty 10 --out eval/reports/bird_final.json
```

## 判定规则

- `--scoring strict`（默认，`results_match`）：
  - 行列维度必须一致；
  - 忽略列别名差异，按列位置逐格比对；
  - `None` / `NaN` 互相等价；
  - 浮点数容差 `abs(a - b) <= 1e-4`；
  - `order_sensitive=false` 时按无序 multiset 语义对比。
- `--scoring bird_ex`（BIRD 官方 Execution Accuracy，对齐 `NVIDIA/auto-ontology-eval`）：
  - 集合语义 `set(gold_rows) == set(pred_rows)`（忽略行序并去重行），保留 `1e-4` 浮点容差与 `None/NaN` 等价。
- 题库原始下载文件与报告产物（`eval/datasets/bird/`、`eval/reports/`）均已加入 `.gitignore`，不提交仓库。
