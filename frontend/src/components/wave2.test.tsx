import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { DashboardWidget, ReportDocument } from "../apiV1/types";
import type { QueryResponse } from "../types";
import { formatLocalDateTime } from "../utils/formatTime";
import { DashboardPanel, DashboardWidgetCard } from "./DashboardPanel";
import { ReportDocumentView, ReportPanel } from "./ReportPanel";
import { EvidenceTracePanel, ResultsPanel, formatTraceEvent, summarizeTrace } from "./ResultsPanel";
import { Sidebar } from "./Sidebar";

const sampleResult: QueryResponse = {
  question: "各品类销售额",
  sql: "SELECT category, SUM(amount) AS revenue FROM orders GROUP BY category",
  columns: ["category", "revenue"],
  rows: [
    { category: "电子", revenue: 1200 },
    { category: "家居", revenue: 800 },
  ],
  row_count: 2,
  chart_hint: "bar",
  execution_time: 0.042,
  valid: true,
  retries: 0,
  from_cache: false,
  error: null,
  trace: {
    matched_glossary: [{ term: "销售额", sql_expr: "SUM(amount)", rule_type: "metric" }],
    matched_examples: [{ question: "按品类汇总销售额", sql_text: "SELECT category, SUM(amount) FROM orders GROUP BY category" }],
    guard_events: ["check_read_query passed"],
    probe_events: ["no retry needed"],
    fanout_events: ["checked 1:N join"],
    stage_timings_ms: { schema: 2.5, llm: 120.3, guard: 0.4, execute: 4.1 },
  },
};

describe("ResultsPanel trace & actions", () => {
  it("summarizeTrace 正确汇总各类证据数量与总耗时", () => {
    const s = summarizeTrace(sampleResult.trace!);
    expect(s.glossary).toHaveLength(1);
    expect(s.examples).toHaveLength(1);
    expect(s.guardEvents).toHaveLength(1);
    expect(s.probeEvents).toHaveLength(1);
    expect(s.fanoutEvents).toHaveLength(1);
    expect(s.totalMs).toBeCloseTo(127.3, 1);
  });

  it("存在 trace 时渲染可折叠可信证据链及明细", () => {
    const html = renderToStaticMarkup(
      <ResultsPanel
        result={sampleResult}
        status="success"
        phase="complete"
        error={null}
      />,
    );
    expect(html).toContain("可信证据链");
    expect(html).toContain("术语 1");
    expect(html).toContain("样例 1");
    expect(html).toContain("安全 1");
    expect(html).toContain("探测 1");
    expect(html).toContain("扇出 1");
    expect(html).toContain("127.3 ms");
    expect(html).toContain("销售额");
    expect(html).toContain("按品类汇总销售额");
    expect(html).toContain("check_read_query passed");
  });

  it("EvidenceTracePanel 安全渲染后端字典形状的 guard/probe/fanout 事件", () => {
    const html = renderToStaticMarkup(
      <EvidenceTracePanel
        trace={{
          guard_events: [
            { stage: "sql_guard", action: "rewrite", attempt: 1, problems: ["missing limit"] },
          ],
          probe_events: [
            { triggered: true, findings_count: 2, feedback: "空值比例过高", outcome: "retried" },
          ],
          fanout_events: [
            { warning: "1:N JOIN 可能放大聚合结果", outcome: "warned" },
          ],
          stage_timings_ms: { guard: 1.2, probe: 5.8 },
        }}
      />,
    );
    expect(html).toContain("[sql_guard]");
    expect(html).toContain("rewrite");
    expect(html).toContain("missing limit");
    expect(html).toContain("已触发");
    expect(html).toContain("发现 2 项");
    expect(html).toContain("空值比例过高");
    expect(html).toContain("retried");
    expect(html).toContain("1:N JOIN 可能放大聚合结果");
    expect(html).toContain("warned");
    expect(html).not.toContain("[object Object]");
    expect(formatTraceEvent("plain text")).toBe("plain text");
    expect(formatTraceEvent({ custom: 123 })).toBe('{"custom":123}');
  });

  it("无 trace 时不渲染可信证据链面板", () => {
    const html = renderToStaticMarkup(
      <ResultsPanel
        result={{ ...sampleResult, trace: null }}
        status="success"
        phase="complete"
        error={null}
      />,
    );
    expect(html).not.toContain("可信证据链");
  });

  it("传入回调且有 SQL 时渲染收藏样例与钉选看板按钮", () => {
    const html = renderToStaticMarkup(
      <ResultsPanel
        result={sampleResult}
        status="success"
        phase="complete"
        error={null}
        onSaveExample={() => {}}
        onPinToDashboard={() => {}}
      />,
    );
    expect(html).toContain("收藏为标准样例");
    expect(html).toContain("钉选到看板");
  });

  it("idle 或报错状态不渲染收藏与钉选按钮", () => {
    const idleHtml = renderToStaticMarkup(
      <ResultsPanel
        result={sampleResult}
        status="idle"
        phase="idle"
        error={null}
        onSaveExample={() => {}}
        onPinToDashboard={() => {}}
      />,
    );
    expect(idleHtml).not.toContain("收藏为标准样例");
    expect(idleHtml).not.toContain("钉选到看板");
  });
});

describe("DashboardPanel & DashboardWidgetCard", () => {
  const widget: DashboardWidget = {
    id: "w_1",
    dashboard_id: "d_1",
    title: "品类营收分布",
    question: "各品类销售额",
    sql_text: "SELECT category, SUM(amount) AS revenue FROM orders GROUP BY category",
    dataset_ids: ["orders"],
    chart_hint: "bar",
    position: 0,
  };

  it("DashboardPanel 初始渲染标题与空状态引导", () => {
    const html = renderToStaticMarkup(<DashboardPanel selectedDatasetIds={["orders"]} />);
    expect(html).toContain("看板视图");
    expect(html).toContain("新建看板");
    expect(html).toContain("还没有保存的看板");
  });

  it("DashboardWidgetCard 渲染图表预览、SQL 与元信息", () => {
    const html = renderToStaticMarkup(
      <DashboardWidgetCard
        widget={widget}
        data={{
          widget_id: "w_1",
          title: widget.title,
          sql_text: widget.sql_text,
          columns: ["category", "revenue"],
          rows: [{ category: "电子", revenue: 1200 }],
          row_count: 1,
          truncated: true,
          chart_hint: "bar",
          execution_time: 0.03,
          error: null,
        }}
        onDelete={() => {}}
      />,
    );
    expect(html).toContain("品类营收分布");
    expect(html).toContain("已截断");
    expect(html).toContain("查看固定 SQL");
    expect(html).toContain("移除");
    expect(html).toContain("dynamic-bars");
  });

  it("DashboardWidgetCard 执行失败时展示错误提示", () => {
    const html = renderToStaticMarkup(
      <DashboardWidgetCard
        widget={widget}
        data={{
          widget_id: "w_1",
          title: widget.title,
          sql_text: widget.sql_text,
          columns: [],
          rows: [],
          row_count: 0,
          truncated: false,
          chart_hint: "table",
          execution_time: 0,
          error: "表不存在",
        }}
      />,
    );
    expect(html).toContain("执行失败");
    expect(html).toContain("表不存在");
  });
});

describe("ReportPanel & ReportDocumentView", () => {
  const baseDoc: ReportDocument = {
    report_id: "rep_42",
    revision: 1,
    title: "Q4 营收复盘报告",
    question: "复盘各品类销售额表现",
    dataset_ids: ["orders"],
    created_at: "2026-12-20 01:00",
    sections: [
      {
        section_id: "sec_1",
        heading: "核心发现",
        summary: "电子品类销售额达到 1,200 元 [art_1]。",
        artifact_ids: ["art_1"],
        key_metrics: [{ label: "电子营收", value: 1200 }],
      },
    ],
    artifacts: [
      {
        artifact_id: "art_1",
        sub_question: "各品类销售额",
        sql: "SELECT category, SUM(amount) AS revenue FROM orders GROUP BY category",
        columns: ["category", "revenue"],
        rows: [{ category: "电子", revenue: 1200 }],
        row_count: 1,
        truncated: false,
        chart_hint: "bar",
        execution_time: 0.05,
        tables_used: ["orders"],
        error: null,
      },
    ],
    evidence_check: {
      verified: true,
      total_claims: 1,
      verified_claims: 1,
      unverified_numbers: [],
      warnings: [],
    },
  };

  it("ReportPanel 渲染规划与生成按钮及空提示", () => {
    const html = renderToStaticMarkup(<ReportPanel selectedDatasetIds={["orders"]} />);
    expect(html).toContain("分析报告");
    expect(html).toContain("生成分析计划");
    expect(html).toContain("生成可追溯报告");
    expect(html).toContain("输入分析目标，或打开历史报告");
    expect(html).not.toContain("在左侧输入分析目标");
  });

  it("ReportDocumentView 渲染 LLM 综合与确定性兜底摘要模式标识", () => {
    const llmHtml = renderToStaticMarkup(
      <ReportDocumentView report={{ ...baseDoc, generation_mode: "llm", fallback_reason: null }} />,
    );
    expect(llmHtml).toContain("LLM 综合");
    expect(llmHtml).not.toContain("确定性兜底摘要");

    const fbHtml = renderToStaticMarkup(
      <ReportDocumentView
        report={{ ...baseDoc, generation_mode: "fallback", fallback_reason: "timeout" }}
      />,
    );
    expect(fbHtml).toContain("确定性兜底摘要");
    expect(fbHtml).toContain("timeout");
  });

  it("formatLocalDateTime 正确格式化 ISO 时间戳并安全回退", () => {
    const formatted = formatLocalDateTime("2026-12-24T12:33:50+00:00");
    expect(formatted).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
    expect(formatLocalDateTime("")).toBe("—");
    expect(formatLocalDateTime("not-a-date")).toBe("not-a-date");
  });

  it("Sidebar 对 REAL 浮点列隐藏唯一徽章，但保留 INTEGER 主键唯一徽章", () => {
    const html = renderToStaticMarkup(
      <Sidebar
        api={{
          health: null,
          schema: null,
          quality: null,
          loading: false,
          error: null,
          status: null,
          code: null,
          workspaceTables: [
            {
              dataset_id: "orders",
              name: "电商订单样本（默认）",
              table_name: "orders",
              row_count: 5000,
              columns: [
                { name: "order_id", type: "INTEGER", is_unique: true },
                { name: "amount", type: "REAL", is_unique: true },
              ],
            },
          ],
          relations: [],
        }}
        history={[]}
        onHistorySelect={() => {}}
        onRefresh={() => {}}
        apiKey=""
        onApiKeyChange={() => {}}
        datasets={[]}
        selectedDatasetIds={["orders"]}
        onSelectedDatasetsChange={() => {}}
        onUploadFile={() => {}}
      />,
    );
    expect((html.match(/col-badge">唯一/g) ?? []).length).toBe(1);
    expect(html).toContain('title="电商订单样本（默认）"');
  });

  it("ReportDocumentView 渲染通过校验标识、章节、[art_N] 证据卡与导出按钮", () => {
    const html = renderToStaticMarkup(
      <ReportDocumentView
        report={baseDoc}
        onCopyMarkdown={() => {}}
        onDownloadMarkdown={() => {}}
      />,
    );
    expect(html).toContain("Q4 营收复盘报告");
    expect(html).toContain("证据校验通过（1 / 1 项数值已核验）");
    expect(html).toContain("[art_1]");
    expect(html).toContain("查看溯源 SQL");
    expect(html).toContain("复制 Markdown");
    expect(html).toContain("下载 .md");
  });

  it("ReportDocumentView 存在未核验数字时展示告警与数值列表", () => {
    const html = renderToStaticMarkup(
      <ReportDocumentView
        report={{
          ...baseDoc,
          evidence_check: {
            verified: false,
            total_claims: 2,
            verified_claims: 1,
            unverified_numbers: ["99999"],
            warnings: ["数值 99999 未在绑定结果中找到"],
          },
        }}
      />,
    );
    expect(html).toContain("存在未核验数字（1 / 2 项已核验）");
    expect(html).toContain("99999");
    expect(html).toContain("数值 99999 未在绑定结果中找到");
  });
});
