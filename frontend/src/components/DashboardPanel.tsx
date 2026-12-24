import { useCallback, useEffect, useState } from "react";

import {
  createDashboardLive,
  deleteDashboardLive,
  deleteDashboardWidgetLive,
  getDashboardLive,
  listDashboardsLive,
  refreshDashboardLive,
} from "../apiV1/client";
import type {
  DashboardDetail,
  DashboardRefreshWidget,
  DashboardSummary,
  DashboardWidget,
} from "../apiV1/types";
import { ChartIcon, RefreshIcon, TableIcon } from "../icons";
import type { QueryResponse } from "../types";
import { formatLocalDateTime } from "../utils/formatTime";
import { ChartPreview } from "./ChartPreview";

type Props = {
  selectedDatasetIds: string[];
  refreshToken?: number;
  onNotify?: (message: string, tone?: "info" | "error") => void;
};

type WidgetChartHint = QueryResponse["chart_hint"];

function normalizeChartHint(hint: string | undefined): WidgetChartHint {
  if (hint === "bar" || hint === "line" || hint === "pie" || hint === "scatter") return hint;
  return "table";
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

/** 可复用的单个看板卡片展示组件（纯展示，便于单测验证）。 */
export function DashboardWidgetCard({
  widget,
  data,
  onDelete,
  busy = false,
}: {
  widget: DashboardWidget;
  data?: DashboardRefreshWidget | null;
  onDelete?: (widgetId: string) => void;
  busy?: boolean;
}) {
  const chartHint = normalizeChartHint(data?.chart_hint ?? widget.chart_hint);
  const [viewMode, setViewMode] = useState<"chart" | "table">(chartHint === "table" ? "table" : "chart");

  const queryLike: QueryResponse | null = data && !data.error
    ? {
        question: widget.question,
        sql: data.sql_text,
        columns: data.columns,
        rows: data.rows,
        row_count: data.row_count,
        chart_hint: chartHint,
        execution_time: data.execution_time,
        valid: true,
        retries: 0,
        from_cache: false,
        error: null,
      }
    : null;

  return (
    <article className="dashboard-widget" aria-label={widget.title}>
      <header className="dashboard-widget__header">
        <div className="dashboard-widget__titles">
          <h3>{widget.title}</h3>
          <p>{widget.question}</p>
        </div>
        <div className="dashboard-widget__actions">
          {queryLike && (
            <div className="mini-toggle" role="group" aria-label="视图切换">
              <button
                type="button"
                className={viewMode === "chart" ? "is-active" : ""}
                onClick={() => setViewMode("chart")}
                title="图表预览"
              >
                <ChartIcon width={13} height={13} />
              </button>
              <button
                type="button"
                className={viewMode === "table" ? "is-active" : ""}
                onClick={() => setViewMode("table")}
                title="表格预览"
              >
                <TableIcon width={13} height={13} />
              </button>
            </div>
          )}
          {onDelete && (
            <button
              type="button"
              className="ghost-danger-btn"
              disabled={busy}
              onClick={() => onDelete(widget.id)}
              aria-label={`移除卡片 ${widget.title}`}
            >
              移除
            </button>
          )}
        </div>
      </header>

      <div className="dashboard-widget__meta">
        {(widget.dataset_ids ?? []).map((ds) => (
          <span className="meta-pill" key={ds}>{ds}</span>
        ))}
        {data && !data.error && (
          <>
            <span className="meta-pill">{data.row_count} 行</span>
            <span className="meta-pill">{data.execution_time.toFixed(3)}s</span>
            {data.truncated && <span className="meta-pill meta-pill--warn">已截断</span>}
          </>
        )}
      </div>

      <div className="dashboard-widget__body">
        {!data && (
          <div className="widget-placeholder">
            <strong>尚未刷新结果</strong>
            <span>点击「刷新看板」以确定性方式重新执行此 SQL。</span>
          </div>
        )}
        {data?.error && (
          <div className="widget-error" role="alert">
            <strong>执行失败</strong>
            <p>{data.error}</p>
          </div>
        )}
        {queryLike && queryLike.rows.length === 0 && (
          <div className="widget-placeholder">
            <strong>查询成功，暂无数据</strong>
          </div>
        )}
        {queryLike && queryLike.rows.length > 0 && viewMode === "chart" && (
          <div className="widget-chart-wrap">
            <ChartPreview result={queryLike} />
          </div>
        )}
        {queryLike && queryLike.rows.length > 0 && viewMode === "table" && (
          <div className="table-wrap widget-table-wrap">
            <table>
              <thead>
                <tr>
                  {queryLike.columns.map((col, idx) => <th key={`${col}#${idx}`}>{col}</th>)}
                </tr>
              </thead>
              <tbody>
                {queryLike.rows.slice(0, 12).map((row, rowIdx) => (
                  <tr key={rowIdx}>
                    {queryLike.columns.map((col, colIdx) => (
                      <td className={typeof row[col] === "number" ? "numeric" : ""} key={`${col}#${colIdx}`}>
                        {formatCell(row[col])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <details className="widget-sql">
        <summary>查看固定 SQL</summary>
        <pre><code>{widget.sql_text}</code></pre>
      </details>
    </article>
  );
}

export function DashboardPanel({ selectedDatasetIds, refreshToken = 0, onNotify }: Props) {
  const [dashboards, setDashboards] = useState<DashboardSummary[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [detail, setDetail] = useState<DashboardDetail | null>(null);
  const [refreshedByWidget, setRefreshedByWidget] = useState<Record<string, DashboardRefreshWidget>>({});
  const [refreshedAt, setRefreshedAt] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");
  const [newDesc, setNewDesc] = useState("");

  const notify = useCallback((message: string, tone: "info" | "error" = "info") => {
    onNotify?.(message, tone);
  }, [onNotify]);

  const runSilentRefresh = useCallback(async (board: DashboardDetail) => {
    if (board.widgets.length === 0) return;
    setRefreshing(true);
    try {
      const refreshed = await refreshDashboardLive(board.id);
      const map: Record<string, DashboardRefreshWidget> = {};
      for (const item of refreshed.data.widgets) {
        map[item.widget_id] = item;
      }
      setRefreshedByWidget(map);
      setRefreshedAt(refreshed.data.refreshed_at);
    } catch (err) {
      setError(err instanceof Error ? err.message : "自动刷新看板失败");
    } finally {
      setRefreshing(false);
    }
  }, []);

  const loadDashboards = useCallback(async (preferId?: string | null) => {
    setLoading(true);
    setError(null);
    try {
      const res = await listDashboardsLive();
      setDashboards(res.data);
      const nextId = preferId && res.data.some((d) => d.id === preferId)
        ? preferId
        : activeId && res.data.some((d) => d.id === activeId)
          ? activeId
          : res.data[0]?.id ?? null;
      setActiveId(nextId);
      if (nextId) {
        const dRes = await getDashboardLive(nextId);
        setDetail(dRes.data);
        await runSilentRefresh(dRes.data);
      } else {
        setDetail(null);
        setRefreshedByWidget({});
        setRefreshedAt(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载看板列表失败");
    } finally {
      setLoading(false);
    }
  }, [activeId, runSilentRefresh]);

  useEffect(() => {
    void loadDashboards();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshToken]);

  async function selectDashboard(id: string) {
    setActiveId(id);
    setRefreshedByWidget({});
    setRefreshedAt(null);
    setError(null);
    setLoading(true);
    try {
      const res = await getDashboardLive(id);
      setDetail(res.data);
      await runSilentRefresh(res.data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载看板详情失败");
    } finally {
      setLoading(false);
    }
  }

  async function handleCreateDashboard(event: React.FormEvent) {
    event.preventDefault();
    const trimmed = newName.trim();
    if (!trimmed) return;
    setLoading(true);
    setError(null);
    try {
      const created = await createDashboardLive(trimmed, newDesc.trim());
      setNewName("");
      setNewDesc("");
      setCreating(false);
      setDetail(created.data);
      setActiveId(created.data.id);
      setRefreshedByWidget({});
      setRefreshedAt(null);
      const listRes = await listDashboardsLive();
      setDashboards(listRes.data);
      notify(`已创建看板「${created.data.name}」`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "创建看板失败";
      setError(msg);
      notify(msg, "error");
    } finally {
      setLoading(false);
    }
  }

  async function handleDeleteDashboard() {
    if (!detail) return;
    setLoading(true);
    setError(null);
    try {
      const targetName = detail.name;
      await deleteDashboardLive(detail.id);
      setRefreshedByWidget({});
      setRefreshedAt(null);
      notify(`已删除看板「${targetName}」`);
      await loadDashboards(null);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "删除看板失败";
      setError(msg);
      notify(msg, "error");
      setLoading(false);
    }
  }

  async function handleRefreshDashboard() {
    if (!detail) return;
    setRefreshing(true);
    setError(null);
    try {
      const res = await refreshDashboardLive(detail.id);
      const map: Record<string, DashboardRefreshWidget> = {};
      for (const item of res.data.widgets) {
        map[item.widget_id] = item;
      }
      setRefreshedByWidget(map);
      setRefreshedAt(res.data.refreshed_at);
      notify(`看板「${res.data.name}」已完成确定性刷新（0 次 LLM 调用）`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "刷新看板失败";
      setError(msg);
      notify(msg, "error");
    } finally {
      setRefreshing(false);
    }
  }

  async function handleDeleteWidget(widgetId: string) {
    if (!detail) return;
    setLoading(true);
    setError(null);
    try {
      await deleteDashboardWidgetLive(detail.id, widgetId);
      setRefreshedByWidget((prev) => {
        const next = { ...prev };
        delete next[widgetId];
        return next;
      });
      const updated = await getDashboardLive(detail.id);
      setDetail(updated.data);
      const listRes = await listDashboardsLive();
      setDashboards(listRes.data);
      notify("已移除看板卡片");
    } catch (err) {
      const msg = err instanceof Error ? err.message : "移除卡片失败";
      setError(msg);
      notify(msg, "error");
    } finally {
      setLoading(false);
    }
  }

  return (
    <section className="panel-page dashboard-page" aria-label="看板视图">
      <header className="panel-page__header">
        <div>
          <span className="eyebrow">Dashboards</span>
          <h1>看板视图</h1>
          <p className="panel-page__subtitle">
            固化经核验的 SQL 卡片，一键确定性刷新（不调用 LLM）。当前工作区表：{selectedDatasetIds.join("、") || "orders"}
          </p>
        </div>
        <div className="panel-page__actions">
          <button
            type="button"
            className="action-chip"
            onClick={() => setCreating((prev) => !prev)}
          >
            {creating ? "取消新建" : "新建看板"}
          </button>
          {detail && (
            <>
              <button
                type="button"
                className="run-button"
                disabled={refreshing || detail.widgets.length === 0}
                onClick={() => void handleRefreshDashboard()}
              >
                <RefreshIcon className={refreshing ? "is-spinning" : ""} width={14} height={14} />
                {refreshing ? "刷新中..." : "刷新看板"}
              </button>
              <button
                type="button"
                className="ghost-danger-btn"
                disabled={loading}
                onClick={() => void handleDeleteDashboard()}
              >
                删除看板
              </button>
            </>
          )}
        </div>
      </header>

      {creating && (
        <form className="inline-card-form" onSubmit={(e) => void handleCreateDashboard(e)}>
          <input
            type="text"
            placeholder="看板名称（如：销售周报看板）"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            required
          />
          <input
            type="text"
            placeholder="看板说明（可选）"
            value={newDesc}
            onChange={(e) => setNewDesc(e.target.value)}
          />
          <button type="submit" className="run-button" disabled={loading || !newName.trim()}>创建</button>
        </form>
      )}

      {error && (
        <div className="result-state result-state--error inline-error" role="alert">
          <span>操作未完成</span>
          <strong>{error}</strong>
        </div>
      )}

      {dashboards.length > 0 && (
        <nav className="pill-bar" aria-label="看板列表">
          {dashboards.map((board) => (
            <button
              key={board.id}
              type="button"
              className={`pill-tab ${board.id === activeId ? "is-active" : ""}`}
              onClick={() => void selectDashboard(board.id)}
            >
              <span>{board.name}</span>
              <small>{board.widget_count}</small>
            </button>
          ))}
        </nav>
      )}

      {refreshedAt && (
        <div className="refresh-banner">
          <span>最近刷新：{formatLocalDateTime(refreshedAt)}</span>
          <span>模式：确定性 SQL 重放（零 LLM）</span>
        </div>
      )}

      {!loading && dashboards.length === 0 && (
        <div className="empty-stage">
          <span>[ dashboards ]</span>
          <strong>还没有保存的看板</strong>
          <p>点击上方「新建看板」，或在「查数工作台」查询结果中点击「钉选到看板」。</p>
        </div>
      )}

      {detail && detail.widgets.length === 0 && (
        <div className="empty-stage">
          <span>[ empty ]</span>
          <strong>看板「{detail.name}」还没有卡片</strong>
          <p>{detail.description || "回到「查数工作台」运行查询后，点击「钉选到看板」即可固定为卡片。"}</p>
        </div>
      )}

      {detail && detail.widgets.length > 0 && (
        <div className="dashboard-grid">
          {detail.widgets.map((widget) => (
            <DashboardWidgetCard
              key={widget.id}
              widget={widget}
              data={refreshedByWidget[widget.id] ?? null}
              onDelete={(widgetId) => void handleDeleteWidget(widgetId)}
              busy={loading || refreshing}
            />
          ))}
        </div>
      )}
    </section>
  );
}
