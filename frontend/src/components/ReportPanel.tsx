import { useCallback, useEffect, useRef, useState } from "react";

import {
  createReportLive,
  getReportLive,
  getReportMarkdownLive,
  listReportsLive,
  planReportLive,
} from "../apiV1/client";
import type {
  ReportArtifact,
  ReportDocument,
  ReportSummary,
} from "../apiV1/types";
import { ChartIcon, CheckIcon, CopyIcon, SparkIcon, TableIcon } from "../icons";
import type { QueryResponse } from "../types";
import { formatLocalDateTime } from "../utils/formatTime";
import { ChartPreview } from "./ChartPreview";

type Props = {
  selectedDatasetIds: string[];
  onNotify?: (message: string, tone?: "info" | "error") => void;
};

function normalizeChartHint(hint: string | undefined): QueryResponse["chart_hint"] {
  if (hint === "bar" || hint === "line" || hint === "pie" || hint === "scatter") return hint;
  return "table";
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

function summaryId(item: ReportSummary): string {
  return item.report_id ?? item.id ?? "";
}

/** 可复用的单个报告证据卡展示组件。 */
export function ReportArtifactCard({
  artifact,
  highlighted = false,
}: {
  artifact: ReportArtifact;
  highlighted?: boolean;
}) {
  const hint = normalizeChartHint(artifact.chart_hint);
  const [mode, setMode] = useState<"table" | "chart">("table");
  const queryLike: QueryResponse | null = !artifact.error
    ? {
        question: artifact.sub_question,
        sql: artifact.sql,
        columns: artifact.columns,
        rows: artifact.rows,
        row_count: artifact.row_count,
        chart_hint: hint,
        execution_time: artifact.execution_time,
        valid: true,
        retries: 0,
        from_cache: false,
        error: null,
        tables_used: artifact.tables_used,
      }
    : null;

  return (
    <article
      id={`artifact-${artifact.artifact_id}`}
      className={`artifact-card ${highlighted ? "is-highlighted" : ""}`}
    >
      <header className="artifact-card__header">
        <div>
          <code className="artifact-tag">[{artifact.artifact_id}]</code>
          <strong>{artifact.sub_question}</strong>
        </div>
        <div className="artifact-card__meta">
          <span>{artifact.row_count} 行</span>
          <span>{artifact.execution_time.toFixed(3)}s</span>
          {artifact.truncated && <span className="meta-pill meta-pill--warn">已截断</span>}
          {queryLike && hint !== "table" && (
            <div className="mini-toggle">
              <button
                type="button"
                className={mode === "table" ? "is-active" : ""}
                onClick={() => setMode("table")}
                title="表格"
              >
                <TableIcon width={13} height={13} />
              </button>
              <button
                type="button"
                className={mode === "chart" ? "is-active" : ""}
                onClick={() => setMode("chart")}
                title="图表"
              >
                <ChartIcon width={13} height={13} />
              </button>
            </div>
          )}
        </div>
      </header>

      {artifact.error && (
        <div className="widget-error" role="alert">
          <strong>子查询执行失败</strong>
          <p>{artifact.error}</p>
        </div>
      )}

      {queryLike && queryLike.rows.length > 0 && mode === "table" && (
        <div className="table-wrap widget-table-wrap">
          <table>
            <thead>
              <tr>{queryLike.columns.map((col, idx) => <th key={`${col}#${idx}`}>{col}</th>)}</tr>
            </thead>
            <tbody>
              {queryLike.rows.slice(0, 10).map((row, rIdx) => (
                <tr key={rIdx}>
                  {queryLike.columns.map((col, cIdx) => (
                    <td className={typeof row[col] === "number" ? "numeric" : ""} key={`${col}#${cIdx}`}>
                      {formatCell(row[col])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {queryLike && queryLike.rows.length > 0 && mode === "chart" && (
        <div className="widget-chart-wrap">
          <ChartPreview result={queryLike} />
        </div>
      )}

      {artifact.sql && (
        <details className="widget-sql">
          <summary>查看溯源 SQL{artifact.tables_used?.length ? `（表：${artifact.tables_used.join(", ")}）` : ""}</summary>
          <pre><code>{artifact.sql}</code></pre>
        </details>
      )}
    </article>
  );
}

/** 可复用的可追溯报告文档渲染组件（纯展示，便于单测验证）。 */
export function ReportDocumentView({
  report,
  onCopyMarkdown,
  onDownloadMarkdown,
  exportBusy = false,
}: {
  report: ReportDocument;
  onCopyMarkdown?: () => void;
  onDownloadMarkdown?: () => void;
  exportBusy?: boolean;
}) {
  const [activeArtifactId, setActiveArtifactId] = useState<string | null>(null);
  const check = report.evidence_check;

  function focusArtifact(artifactId: string) {
    setActiveArtifactId(artifactId);
    const el = document.getElementById(`artifact-${artifactId}`);
    el?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  return (
    <div className="report-doc">
      <header className="report-doc__header">
        <div>
          <div className="report-doc__eyebrow">
            <span>报告 #{report.report_id}</span>
            <span>v{report.revision}</span>
            <span>{formatLocalDateTime(report.created_at)}</span>
            {report.generation_mode && (
              <span
                className={`mode-badge ${report.generation_mode === "llm" ? "is-llm" : "is-fallback"}`}
                title={report.generation_mode === "llm" ? "由大模型基于查询证据工件综合撰写" : (report.fallback_reason || "已回退为确定性模板摘要")}
              >
                {report.generation_mode === "llm" ? "LLM 综合" : "确定性兜底摘要"}
              </span>
            )}
          </div>
          {report.generation_mode === "fallback" && report.fallback_reason && (
            <p className="report-mode-note">摘要已回退至确定性模板：{report.fallback_reason}</p>
          )}
          <h2>{report.title}</h2>
          <p className="report-doc__question">{report.question}</p>
        </div>
        {(onCopyMarkdown || onDownloadMarkdown) && (
          <div className="report-doc__exports">
            {onCopyMarkdown && (
              <button type="button" className="action-chip" disabled={exportBusy} onClick={onCopyMarkdown}>
                <CopyIcon width={13} height={13} />
                复制 Markdown
              </button>
            )}
            {onDownloadMarkdown && (
              <button type="button" className="action-chip" disabled={exportBusy} onClick={onDownloadMarkdown}>
                下载 .md
              </button>
            )}
          </div>
        )}
      </header>

      <div className={`evidence-banner ${check.verified ? "is-verified" : "is-warn"}`} role="status">
        <div className="evidence-banner__head">
          <strong>
            {check.verified ? <CheckIcon width={14} height={14} /> : null}
            {check.verified
              ? `证据校验通过（${check.verified_claims} / ${check.total_claims} 项数值已核验）`
              : `存在未核验数字（${check.verified_claims} / ${check.total_claims} 项已核验）`}
          </strong>
          {report.dataset_ids.length > 0 && (
            <span className="evidence-banner__ds">数据源：{report.dataset_ids.join(", ")}</span>
          )}
        </div>
        {check.unverified_numbers.length > 0 && (
          <div className="evidence-banner__detail">
            <span>未匹配数值：</span>
            {check.unverified_numbers.map((num, idx) => (
              <code className="error-code" key={`${num}-${idx}`}>{num}</code>
            ))}
          </div>
        )}
        {check.warnings.length > 0 && (
          <ul className="evidence-warnings">
            {check.warnings.map((warning, idx) => <li key={idx}>{warning}</li>)}
          </ul>
        )}
      </div>

      <section className="report-sections" aria-label="分析章节">
        {report.sections.map((section) => (
          <article className="report-section-card" key={section.section_id}>
            <header>
              <h3>{section.heading}</h3>
              <div className="artifact-refs">
                {section.artifact_ids.map((artId) => (
                  <button
                    type="button"
                    key={artId}
                    className={`artifact-ref-btn ${activeArtifactId === artId ? "is-active" : ""}`}
                    onClick={() => focusArtifact(artId)}
                  >
                    [{artId}]
                  </button>
                ))}
              </div>
            </header>
            <p className="report-section-card__summary">{section.summary}</p>
            {section.key_metrics.length > 0 && (
              <div className="key-metrics-row">
                {section.key_metrics.map((metric, idx) => (
                  <div className="metric-chip" key={idx}>
                    <span>{String(metric.label ?? metric.name ?? "指标")}</span>
                    <strong>{formatCell(metric.value)}</strong>
                  </div>
                ))}
              </div>
            )}
          </article>
        ))}
      </section>

      <section className="report-artifacts" aria-label="证据 SQL 与结果">
        <h3 className="section-heading-plain">绑定证据 ({report.artifacts.length})</h3>
        <div className="artifact-list">
          {report.artifacts.map((artifact) => (
            <ReportArtifactCard
              key={artifact.artifact_id}
              artifact={artifact}
              highlighted={activeArtifactId === artifact.artifact_id}
            />
          ))}
        </div>
      </section>
    </div>
  );
}

export function ReportPanel({ selectedDatasetIds, onNotify }: Props) {
  const [question, setQuestion] = useState("");
  const [title, setTitle] = useState("");
  const [subQuestions, setSubQuestions] = useState<string[]>([]);
  const [planning, setPlanning] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [exportBusy, setExportBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedReports, setSavedReports] = useState<ReportSummary[]>([]);
  const [activeReport, setActiveReport] = useState<ReportDocument | null>(null);
  const reportMainRef = useRef<HTMLDivElement>(null);

  function scrollToReportMain() {
    reportMainRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  const notify = useCallback((message: string, tone: "info" | "error" = "info") => {
    onNotify?.(message, tone);
  }, [onNotify]);

  const loadReports = useCallback(async () => {
    try {
      const res = await listReportsLive();
      setSavedReports(res.data);
    } catch {
      /* 列表失败时保持当前状态，主流程仍可生成 */
    }
  }, []);

  useEffect(() => {
    void loadReports();
  }, [loadReports]);

  async function handlePlan() {
    const trimmed = question.trim();
    if (!trimmed) return;
    setPlanning(true);
    setError(null);
    try {
      const res = await planReportLive(trimmed, selectedDatasetIds);
      setSubQuestions(res.data.sub_questions);
      if (res.data.plan_mode === "fallback") {
        const suffix = res.data.fallback_reason ? `（${res.data.fallback_reason}）` : "";
        notify(`LLM 规划不可用，已回退确定性拆解 ${res.data.sub_questions.length} 个子问题${suffix}`, "error");
      } else {
        notify(`已拆解 ${res.data.sub_questions.length} 个子问题，可编辑后生成报告`);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "生成分析计划失败";
      setError(msg);
      notify(msg, "error");
    } finally {
      setPlanning(false);
    }
  }

  async function handleGenerateReport() {
    const trimmed = question.trim();
    if (!trimmed) return;
    setGenerating(true);
    setError(null);
    try {
      const cleanedSubs = subQuestions.map((s) => s.trim()).filter(Boolean);
      const res = await createReportLive({
        question: trimmed,
        title: title.trim() || undefined,
        sub_questions: cleanedSubs.length > 0 ? cleanedSubs : undefined,
        datasetIds: selectedDatasetIds,
      });
      setActiveReport(res.data);
      await loadReports();
      scrollToReportMain();
      notify(
        res.data.evidence_check.verified
          ? "报告已生成，所有引用数字均通过证据校验"
          : "报告已生成，请注意检查未核验数字提示",
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : "生成分析报告失败";
      setError(msg);
      notify(msg, "error");
    } finally {
      setGenerating(false);
    }
  }

  async function handleOpenReport(reportId: string) {
    if (!reportId) return;
    setError(null);
    try {
      const res = await getReportLive(reportId);
      setActiveReport(res.data);
      scrollToReportMain();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "读取报告失败";
      setError(msg);
      notify(msg, "error");
    }
  }

  async function handleCopyMarkdown() {
    if (!activeReport) return;
    setExportBusy(true);
    try {
      const res = await getReportMarkdownLive(activeReport.report_id);
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(res.data.markdown);
        notify("已复制报告 Markdown");
      } else {
        notify("当前环境不支持自动复制，请使用下载 .md", "error");
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : "导出 Markdown 失败", "error");
    } finally {
      setExportBusy(false);
    }
  }

  async function handleDownloadMarkdown() {
    if (!activeReport) return;
    setExportBusy(true);
    try {
      const res = await getReportMarkdownLive(activeReport.report_id);
      const blob = new Blob([res.data.markdown], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `${activeReport.report_id}.md`;
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      URL.revokeObjectURL(url);
      notify(`已下载 ${activeReport.report_id}.md`);
    } catch (err) {
      notify(err instanceof Error ? err.message : "下载 Markdown 失败", "error");
    } finally {
      setExportBusy(false);
    }
  }

  function updateSubQuestion(index: number, nextValue: string) {
    setSubQuestions((current) => current.map((item, idx) => (idx === index ? nextValue : item)));
  }

  function removeSubQuestion(index: number) {
    setSubQuestions((current) => current.filter((_, idx) => idx !== index));
  }

  function addSubQuestion() {
    setSubQuestions((current) => [...current, ""]);
  }

  return (
    <section className="panel-page report-page" aria-label="分析报告">
      <header className="panel-page__header">
        <div>
          <span className="eyebrow">Traceable Reports</span>
          <h1>分析报告</h1>
          <p className="panel-page__subtitle">
            先规划可编辑子问题，再逐项执行 SQL 并自动进行数值证据核验（引用绑定 [art_N]）。当前表：{selectedDatasetIds.join("、") || "orders"}
          </p>
        </div>
      </header>

      <div className="report-layout">
        <aside className="report-sidebar">
          <div className="report-builder">
            <span className="section-label">报告构建</span>
            <input
              type="text"
              className="report-input"
              placeholder="报告标题（可选）"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
            <textarea
              className="report-textarea"
              placeholder="输入分析目标，例如：全面复盘近三个月各品类营收表现与异常波动"
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              rows={3}
            />
            <div className="report-builder__actions">
              <button
                type="button"
                className="action-chip"
                disabled={planning || generating || !question.trim()}
                onClick={() => void handlePlan()}
              >
                <SparkIcon width={13} height={13} />
                {planning ? "规划中..." : "生成分析计划"}
              </button>
              <button
                type="button"
                className="run-button"
                disabled={generating || planning || !question.trim()}
                onClick={() => void handleGenerateReport()}
              >
                {generating ? "生成中..." : "生成可追溯报告"}
              </button>
            </div>

            {subQuestions.length > 0 && (
              <div className="subq-editor">
                <div className="subq-editor__head">
                  <span>子问题计划（可编辑）</span>
                  <button type="button" className="mini-link-btn" onClick={addSubQuestion}>+ 添加</button>
                </div>
                {subQuestions.map((sub, idx) => (
                  <div className="subq-row" key={idx}>
                    <span className="subq-row__idx">{idx + 1}</span>
                    <input
                      type="text"
                      value={sub}
                      onChange={(e) => updateSubQuestion(idx, e.target.value)}
                      placeholder="输入子问题"
                    />
                    <button
                      type="button"
                      className="ghost-danger-btn"
                      onClick={() => removeSubQuestion(idx)}
                      aria-label={`删除子问题 ${idx + 1}`}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="saved-reports">
            <span className="section-label">已保存报告 ({savedReports.length})</span>
            {savedReports.length === 0 ? (
              <p className="history-empty">暂无已保存报告。</p>
            ) : (
              <div className="saved-reports__list">
                {savedReports.map((item) => {
                  const id = summaryId(item);
                  const active = activeReport?.report_id === id;
                  return (
                    <button
                      type="button"
                      key={id || item.created_at}
                      className={`saved-report-item ${active ? "is-active" : ""}`}
                      onClick={() => void handleOpenReport(id)}
                    >
                      <strong>{item.title}</strong>
                      <small>{formatLocalDateTime(item.created_at)}</small>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </aside>

        <div className="report-main" ref={reportMainRef}>
          {error && (
            <div className="result-state result-state--error inline-error" role="alert">
              <span>操作未完成</span>
              <strong>{error}</strong>
            </div>
          )}

          {generating && (
            <div className="empty-stage">
              <span>[ generating ]</span>
              <strong>正在执行子查询并核验报告证据...</strong>
              <p>每项数据结论都会绑定 [art_N] 溯源 SQL 与结果。</p>
            </div>
          )}

          {!generating && !activeReport && (
            <div className="empty-stage">
              <span>[ reports ]</span>
              <strong>输入分析目标，或打开历史报告</strong>
              <p>生成后的报告包含章节结论、绑定 SQL 证据卡、数值核验状态及 Markdown 导出。</p>
            </div>
          )}

          {!generating && activeReport && (
            <ReportDocumentView
              report={activeReport}
              onCopyMarkdown={() => void handleCopyMarkdown()}
              onDownloadMarkdown={() => void handleDownloadMarkdown()}
              exportBusy={exportBusy}
            />
          )}
        </div>
      </div>
    </section>
  );
}
