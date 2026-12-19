import { useState } from "react";

import type { QueryTrace } from "../apiV1/types";
import { ChartIcon, CodeIcon, TableIcon } from "../icons";
import type { QueryPhase, QueryResponse, QueryStatus } from "../types";
import { ChartPreview } from "./ChartPreview";

type Tab = "table" | "chart" | "sql";
type Props = {
  result: QueryResponse;
  status: QueryStatus;
  phase: QueryPhase;
  error: string | null;
  /** 分页信息（缺省 = 全量展示） */
  paging?: { page: number; totalPages: number; truncated: boolean } | null;
  onPageChange?: (page: number) => void;
  /** 统一错误码 */
  errorCode?: string | null;
  /** 可选：收藏为标准样例（OPT-12） */
  onSaveExample?: (result: QueryResponse) => void | Promise<void>;
  /** 可选：钉选到看板（OPT-15） */
  onPinToDashboard?: (result: QueryResponse) => void | Promise<void>;
  /** 动作执行中时禁用按钮 */
  actionBusy?: boolean;
};

const phaseLabels: Partial<Record<QueryPhase, string>> = {
  schema: "正在读取 Schema",
  generate: "正在生成 SQL",
  validate: "正在校验查询安全性",
  execute: "正在执行查询",
};

const stageLabels: Record<string, string> = {
  schema: "Schema 读取",
  llm: "LLM 生成",
  guard: "安全校验",
  execute: "SQL 执行",
  probe: "结果探测",
};

function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

export function formatTraceEvent(event: string | Record<string, unknown>): string {
  if (typeof event === "string") return event;
  if (!event || typeof event !== "object") return String(event);

  // guard_events: { stage, action, attempt?, problems?: string[] }
  if ("stage" in event || "action" in event || "problems" in event) {
    const parts: string[] = [];
    if (event.stage) parts.push(`[${String(event.stage)}]`);
    if (event.action) parts.push(String(event.action));
    if (event.attempt !== undefined && event.attempt !== null) {
      parts.push(`第 ${String(event.attempt)} 次`);
    }
    if (Array.isArray(event.problems) && event.problems.length > 0) {
      parts.push(`问题: ${event.problems.map(String).join("; ")}`);
    }
    if (parts.length > 0) return parts.join(" · ");
  }

  // probe_events: { triggered: boolean, findings_count: number, feedback: string, outcome: string }
  if ("triggered" in event || "findings_count" in event || "feedback" in event) {
    const parts: string[] = [];
    if (typeof event.triggered === "boolean") parts.push(event.triggered ? "已触发" : "未触发");
    if (event.findings_count !== undefined && event.findings_count !== null) {
      parts.push(`发现 ${String(event.findings_count)} 项`);
    }
    if (event.outcome) parts.push(`结果: ${String(event.outcome)}`);
    if (event.feedback) parts.push(String(event.feedback));
    if (parts.length > 0) return parts.join(" · ");
  }

  // fanout_events: { warning: string, outcome: string }
  if ("warning" in event) {
    const parts: string[] = [];
    if (event.warning) parts.push(String(event.warning));
    if (event.outcome) parts.push(`结果: ${String(event.outcome)}`);
    if (parts.length > 0) return parts.join(" · ");
  }

  if (event.outcome) return String(event.outcome);
  try {
    return JSON.stringify(event);
  } catch {
    return String(event);
  }
}

function formatTraceEntry(entry: Record<string, unknown>): { title: string; detail: string } {
  const title = String(entry.term ?? entry.question ?? entry.title ?? entry.id ?? "条目");
  const detailParts: string[] = [];
  if (entry.definition) detailParts.push(String(entry.definition));
  if (entry.sql_expr) detailParts.push(`SQL: ${String(entry.sql_expr)}`);
  if (entry.sql_text) detailParts.push(`SQL: ${String(entry.sql_text)}`);
  if (entry.rule_type) detailParts.push(String(entry.rule_type) === "filter_rule" ? "过滤规则" : "指标");
  if (entry.synonyms) detailParts.push(`同义词: ${String(entry.synonyms)}`);
  if (entry.status) detailParts.push(`状态: ${String(entry.status)}`);
  return { title, detail: detailParts.join(" · ") };
}

export function summarizeTrace(trace: QueryTrace) {
  const glossary = trace.matched_glossary ?? [];
  const examples = trace.matched_examples ?? [];
  const guardEvents = trace.guard_events ?? [];
  const probeEvents = trace.probe_events ?? [];
  const fanoutEvents = trace.fanout_events ?? [];
  const timings = Object.entries(trace.stage_timings_ms ?? {}).filter(
    ([, val]) => typeof val === "number" && Number.isFinite(val),
  );
  const totalMs = timings.reduce((sum, [, val]) => sum + val, 0);
  return {
    glossary,
    examples,
    guardEvents,
    probeEvents,
    fanoutEvents,
    timings,
    totalMs,
    hasAny:
      glossary.length > 0 ||
      examples.length > 0 ||
      guardEvents.length > 0 ||
      probeEvents.length > 0 ||
      fanoutEvents.length > 0 ||
      timings.length > 0,
  };
}

/** 可信证据链（OPT-14）可折叠面板。 */
export function EvidenceTracePanel({ trace }: { trace: QueryTrace }) {
  const summary = summarizeTrace(trace);
  return (
    <details className="trace-panel">
      <summary className="trace-panel__summary">
        <span className="trace-panel__title">可信证据链</span>
        <span className="trace-badges">
          <span className="trace-badge">术语 {summary.glossary.length}</span>
          <span className="trace-badge">样例 {summary.examples.length}</span>
          <span className="trace-badge">安全 {summary.guardEvents.length}</span>
          <span className="trace-badge">探测 {summary.probeEvents.length}</span>
          <span className="trace-badge">扇出 {summary.fanoutEvents.length}</span>
          {summary.timings.length > 0 && (
            <span className="trace-badge trace-badge--accent">耗时 {summary.totalMs.toFixed(1)} ms</span>
          )}
        </span>
      </summary>
      <div className="trace-panel__body">
        {!summary.hasAny && <p className="trace-empty">本次查询未记录额外的证据明细。</p>}

        {summary.timings.length > 0 && (
          <div className="trace-group">
            <h4>阶段耗时 (ms)</h4>
            <div className="trace-timings">
              {summary.timings.map(([stage, ms]) => (
                <div className="trace-timing-chip" key={stage}>
                  <span>{stageLabels[stage] ?? stage}</span>
                  <strong>{ms.toFixed(1)} ms</strong>
                </div>
              ))}
            </div>
          </div>
        )}

        {summary.glossary.length > 0 && (
          <div className="trace-group">
            <h4>命中业务术语 ({summary.glossary.length})</h4>
            <ul className="trace-list">
              {summary.glossary.map((item, idx) => {
                const parsed = formatTraceEntry(item);
                return (
                  <li key={idx}>
                    <strong>{parsed.title}</strong>
                    {parsed.detail && <span>{parsed.detail}</span>}
                  </li>
                );
              })}
            </ul>
          </div>
        )}

        {summary.examples.length > 0 && (
          <div className="trace-group">
            <h4>命中标准样例 ({summary.examples.length})</h4>
            <ul className="trace-list">
              {summary.examples.map((item, idx) => {
                const parsed = formatTraceEntry(item);
                return (
                  <li key={idx}>
                    <strong>{parsed.title}</strong>
                    {parsed.detail && <code>{parsed.detail}</code>}
                  </li>
                );
              })}
            </ul>
          </div>
        )}

        {summary.guardEvents.length > 0 && (
          <div className="trace-group">
            <h4>安全校验事件 ({summary.guardEvents.length})</h4>
            <ul className="trace-list trace-list--compact">
              {summary.guardEvents.map((event, idx) => <li key={idx}>{formatTraceEvent(event)}</li>)}
            </ul>
          </div>
        )}

        {summary.probeEvents.length > 0 && (
          <div className="trace-group">
            <h4>探测与重试事件 ({summary.probeEvents.length})</h4>
            <ul className="trace-list trace-list--compact">
              {summary.probeEvents.map((event, idx) => <li key={idx}>{formatTraceEvent(event)}</li>)}
            </ul>
          </div>
        )}

        {summary.fanoutEvents.length > 0 && (
          <div className="trace-group">
            <h4>扇出检测事件 ({summary.fanoutEvents.length})</h4>
            <ul className="trace-list trace-list--compact trace-list--warn">
              {summary.fanoutEvents.map((event, idx) => <li key={idx}>{formatTraceEvent(event)}</li>)}
            </ul>
          </div>
        )}
      </div>
    </details>
  );
}

/** P1-22/P2-55：按错误码给出针对性引导（401/429/超时/网络）。 */
const errorCodeHints: Record<string, string> = {
  AUTH_REQUIRED: "API Key 无效或缺失，请在左侧「访问密钥」中重新粘贴有效 Key。",
  RATE_LIMITED: "请求过于频繁或今日配额已用尽，请稍后重试。",
  QUERY_TIMEOUT: "请求超时（30 秒无响应），请检查网络或稍后重试。",
  NETWORK_ERROR: "网络连接失败，请检查网络与 API 地址后重试。",
};

export function ResultsPanel({
  result,
  status,
  phase,
  error,
  paging,
  onPageChange,
  errorCode,
  onSaveExample,
  onPinToDashboard,
  actionBusy = false,
}: Props) {
  const [tab, setTab] = useState<Tab>("table");
  const loading = status === "loading";
  const idle = status === "idle";
  const empty = !loading && !idle && !error && result.rows.length === 0;
  const hasSql = result.sql.trim().length > 0;
  const showActions = !loading && !idle && !error && hasSql && Boolean(onSaveExample || onPinToDashboard);

  return (
    <section className="results-panel" aria-busy={loading}>
      <header className="results-header">
        <nav className="tabs" aria-label="查询结果视图">
          <button className={tab === "table" ? "is-active" : ""} type="button" onClick={() => setTab("table")}><TableIcon />结果</button>
          <button className={tab === "chart" ? "is-active" : ""} type="button" onClick={() => setTab("chart")}><ChartIcon />图表</button>
          <button className={tab === "sql" ? "is-active" : ""} type="button" onClick={() => setTab("sql")}><CodeIcon />SQL</button>
        </nav>
        <div className="result-summary">
          <span>{result.row_count} 行</span><span>{result.columns.length} 列</span><span>{result.execution_time.toFixed(3)}s</span>
        </div>
      </header>

      {showActions && (
        <div className="result-actions-bar" role="toolbar" aria-label="查询结果快捷操作">
          <span className="result-actions-bar__hint">沉淀与复用</span>
          <div className="result-actions-bar__buttons">
            {onSaveExample && (
              <button
                type="button"
                className="action-chip"
                disabled={actionBusy}
                onClick={() => void onSaveExample(result)}
              >
                收藏为标准样例
              </button>
            )}
            {onPinToDashboard && (
              <button
                type="button"
                className="action-chip action-chip--accent"
                disabled={actionBusy}
                onClick={() => void onPinToDashboard(result)}
              >
                钉选到看板
              </button>
            )}
          </div>
        </div>
      )}

      <div className="results-content">
        {error && (
          <div className="result-state result-state--error" role="alert">
            <span>查询未完成{errorCode ? <code className="error-code">{errorCode}</code> : null}</span><strong>{error}</strong><p>{(errorCode && errorCodeHints[errorCode]) ?? "可以调整问题后重新运行，已有结果不会丢失。"}</p>
          </div>
        )}
        {paging?.truncated && !error && (
          <div className="result-state result-state--notice" role="status">
            <span>结果已截断<code className="error-code">RESULT_TRUNCATED</code></span><strong>超过 100 行上限，仅返回前 100 行，请加筛选条件后重试。</strong>
          </div>
        )}
        {idle && !error && (
          <div className="result-state" role="status">
            <span>[ idle ]</span><strong>还没有查询</strong><p>在上方输入问题并运行，结果会显示在这里。</p>
          </div>
        )}
        {empty && (
          <div className="result-state" role="status">
            <span>[ empty ]</span><strong>查询成功，但没有返回数据</strong><p>尝试放宽时间、地区或金额条件。</p>
          </div>
        )}
        {!error && !empty && tab === "table" && (
          <div className="table-wrap">
            <table>
              {/* P2-54：SQL 返回重复列名（JOIN 常见）时以「列名#序号」消解 key 冲突 */}
              <thead><tr>{result.columns.map((column, columnIndex) => <th key={`${column}#${columnIndex}`}>{column}</th>)}</tr></thead>
              <tbody>
                {result.rows.map((row, rowIndex) => (
                  <tr key={rowIndex}>
                    {result.columns.map((column, columnIndex) => (
                      <td className={typeof row[column] === "number" ? "numeric" : ""} key={`${column}#${columnIndex}`}>
                        {columnIndex === 0 && <span className="category-dot" />}{formatValue(row[column])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="table-footer"><span>{`问题：${result.question}`}</span>{paging && onPageChange ? (
              <span className="pager">
                <span>{result.rows.length} / {result.row_count}</span>
                <button type="button" onClick={() => onPageChange(paging.page - 1)} disabled={loading || paging.page <= 1}>上一页</button>
                <span>第 {paging.page} / {paging.totalPages} 页</span>
                <button type="button" onClick={() => onPageChange(paging.page + 1)} disabled={loading || paging.page >= paging.totalPages}>下一页</button>
              </span>
            ) : <span>{result.rows.length} / {result.row_count}</span>}</div>
          </div>
        )}
        {!error && !empty && tab === "chart" && <ChartPreview result={result} />}
        {!error && !empty && tab === "sql" && <pre className="mobile-sql"><code>{result.sql || "-- 暂无 SQL"}</code></pre>}
        {!error && !idle && result.trace && <EvidenceTracePanel trace={result.trace} />}
        {loading && (
          <div className="query-loading" role="status" aria-live="polite">
            <div className="query-loading__mark"><i /><i /><i /></div>
            <strong>{phaseLabels[phase] ?? "正在处理查询"}</strong>
            <span>结果完成后会自动更新表格、图表和执行详情</span>
          </div>
        )}
      </div>
    </section>
  );
}
