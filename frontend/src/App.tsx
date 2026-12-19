import { useCallback, useEffect, useRef, useState } from "react";

import { BrandMark } from "./components/BrandMark";
import { DashboardPanel } from "./components/DashboardPanel";
import { Inspector } from "./components/Inspector";
import { QueryComposer } from "./components/QueryComposer";
import { ReportPanel } from "./components/ReportPanel";
import { ResultsPanel } from "./components/ResultsPanel";
import { Sidebar } from "./components/Sidebar";
import {
  API_KEY_STORAGE_KEY,
  DEFAULT_PAGE_SIZE,
  V1ApiError,
  addDashboardWidgetLive,
  createDashboardLive,
  createExampleLive,
  listDashboardsLive,
  listDatasetsLive,
  loadWorkspaceMultiOverviewV1Live,
  runQueryV1Live,
  saveRelationsLive,
  toQueryResponse,
  uploadDatasetBatchLive,
  uploadDatasetLive,
} from "./apiV1/client";
import { HISTORY_LIMIT, buildHistoryItem, readHistory, readTheme, saveHistory, saveTheme, type HistoryMetrics } from "./history";
import type { DatasetInfo, TableRelationInput } from "./apiV1/types";
import { GithubIcon, ThemeIcon } from "./icons";
import type { ApiState, QueryHistoryItem, QueryPhase, QueryResponse, QueryStatus } from "./types";

const initialApiState: ApiState = { health: null, schema: null, quality: null, loading: true, error: null, status: null, code: null, workspaceTables: [], relations: [] };
const queryPhases: QueryPhase[] = ["schema", "generate", "validate", "execute"];
const emptyResult: QueryResponse = {
  question: "",
  sql: "",
  columns: [],
  rows: [],
  row_count: 0,
  chart_hint: "table",
  execution_time: 0,
  valid: false,
  retries: 0,
  from_cache: false,
  error: null,
};
type ThemeMode = "dark" | "light";
type WorkspaceView = "query" | "dashboards" | "reports";
type ToastNotice = { message: string; tone: "info" | "error" };

/** P1-22：概览错误按码给出针对性短标签（连接指示器）。 */
function apiErrorLabel(code: string | null): string {
  if (code === "AUTH_REQUIRED") return "Key 无效";
  if (code === "RATE_LIMITED") return "请求受限";
  if (code === "NETWORK_ERROR") return "网络错误";
  if (code === "QUERY_TIMEOUT") return "请求超时";
  return "连接失败";
}

export default function App() {
  const [api, setApi] = useState<ApiState>(initialApiState);
  const [question, setQuestion] = useState("");
  const [result, setResult] = useState<QueryResponse>(emptyResult);
  const [queryStatus, setQueryStatus] = useState<QueryStatus>("idle");
  const [phase, setPhase] = useState<QueryPhase>("idle");
  const [queryError, setQueryError] = useState<string | null>(null);
  const [history, setHistory] = useState<QueryHistoryItem[]>(readHistory);
  const [paging, setPaging] = useState<{ page: number; totalPages: number; truncated: boolean } | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [requestId, setRequestId] = useState<string | null>(null);
  const [datasets, setDatasets] = useState<DatasetInfo[]>([]);
  const [selectedDatasetIds, setSelectedDatasetIds] = useState<string[]>(["orders"]);
  const [view, setView] = useState<WorkspaceView>("query");
  const [actionBusy, setActionBusy] = useState(false);
  const [dashboardRefreshToken, setDashboardRefreshToken] = useState(0);
  const [toast, setToast] = useState<ToastNotice | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  // P2-53：同一渲染帧内双击防并发（queryStatus 闭包值做不到同步互斥）
  const inflightRef = useRef(false);
  // P2-52：在途查询的 AbortController，切换数据集时取消
  const queryAbortRef = useRef<AbortController | null>(null);
  const [apiKey, setApiKey] = useState(() => {
    try { return localStorage.getItem(API_KEY_STORAGE_KEY) ?? ""; } catch { return ""; }
  });
  const [theme, setTheme] = useState<ThemeMode>(readTheme);

  const refreshOverview = useCallback(async (signal?: AbortSignal) => {
    setApi((current) => ({ ...current, loading: true, error: null, status: null, code: null }));
    try {
      const [overview, ds] = await Promise.all([
        loadWorkspaceMultiOverviewV1Live(signal, selectedDatasetIds),
        listDatasetsLive(signal),
      ]);
      setDatasets(ds.data);
      setApi({
        health: overview.health,
        schema: overview.schema,
        quality: overview.quality,
        workspaceTables: overview.workspaceTables,
        relations: overview.relations,
        loading: false,
        error: null,
        status: null,
        code: null,
      });
    } catch (error) {
      // P1-21：数据集/Key 切换导致的过期请求（AbortController 已取消）静默丢弃，不用旧响应覆盖新状态
      if (signal?.aborted) return;
      if (error instanceof V1ApiError) {
        // P1-22：保留 V1ApiError 的 status/code，供 401/429 针对性提示
        setApi((current) => ({ ...current, loading: false, error: error.message, status: error.status, code: error.code }));
      } else {
        // P1-22：网络错误（断网等非信封错误）单独提示
        setApi((current) => ({ ...current, loading: false, error: "网络错误：无法连接数据服务，请检查网络与 API 地址后重试。", status: null, code: "NETWORK_ERROR" }));
      }
    }
  }, [selectedDatasetIds]);

  function changeApiKey(next: string) {
    setApiKey(next);
    try {
      if (next) localStorage.setItem(API_KEY_STORAGE_KEY, next);
      else localStorage.removeItem(API_KEY_STORAGE_KEY);
    } catch { /* 隐私模式下仅内存生效 */ }
    void refreshOverview();
  }

  function changeSelectedDatasets(nextIds: string[]) {
    const normalized = Array.from(new Set(nextIds.map((id) => id.trim()).filter(Boolean))).slice(0, 10);
    if (normalized.length === 0) return;
    if (normalized.length === selectedDatasetIds.length && normalized.every((id, idx) => id === selectedDatasetIds[idx])) {
      return;
    }
    // P2-52：切换数据集集合时取消在途查询，旧数据集的迟到响应不再覆盖展示
    queryAbortRef.current?.abort();
    setSelectedDatasetIds(normalized);
    setPaging(null);
    setQueryError(null);
    setErrorCode(null);
    setRequestId(null);
    if (inflightRef.current) {
      // 在途查询被取消：回到初始态，避免旧结果以新数据集名义展示
      setQueryStatus("idle");
      setPhase("idle");
      setResult(emptyResult);
    }
  }

  async function uploadFile(file: File) {
    setQueryError(null);
    setErrorCode(null);
    const lowerName = file.name.toLowerCase();
    const isBatchSource = lowerName.endsWith(".xlsx") || lowerName.endsWith(".sqlite") || lowerName.endsWith(".db");
    try {
      let nextSelected: string[];
      if (isBatchSource) {
        const imported = await uploadDatasetBatchLive(file);
        nextSelected = imported.data.datasets.map((item) => item.id).slice(0, 10);
      } else {
        const uploaded = await uploadDatasetLive(file);
        nextSelected = [uploaded.data.id];
      }
      const ds = await listDatasetsLive();
      setDatasets(ds.data);
      // P2-52 同源：上传成功同样切换数据集，取消在途查询避免旧数据集结果覆盖展示
      queryAbortRef.current?.abort();
      if (inflightRef.current) {
        setQueryStatus("idle");
        setPhase("idle");
        setResult(emptyResult);
      }
      if (nextSelected.length > 0) {
        setSelectedDatasetIds(nextSelected);
      }
    } catch (error) {
      const code = error instanceof V1ApiError ? error.code : "SERVICE_UNAVAILABLE";
      setQueryStatus("error");
      setQueryError(error instanceof Error ? error.message : "上传失败");
      setErrorCode(code);
    }
  }

  async function saveRelations(items: TableRelationInput[]) {
    setQueryError(null);
    setErrorCode(null);
    try {
      const saved = await saveRelationsLive(items, selectedDatasetIds);
      setApi((current) => ({ ...current, relations: saved.data }));
    } catch (error) {
      const code = error instanceof V1ApiError ? error.code : "SERVICE_UNAVAILABLE";
      setQueryError(error instanceof Error ? error.message : "保存表间关联失败");
      setErrorCode(code);
    }
  }

  useEffect(() => {
    // P1-21：useEffect 内 AbortController，依赖（数据集）变化时自动取消上一轮概览请求
    const controller = new AbortController();
    void refreshOverview(controller.signal);
    return () => controller.abort();
  }, [refreshOverview]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    saveTheme(theme);
  }, [theme]);

  useEffect(() => {
    return () => {
      if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    };
  }, []);

  const showToast = useCallback((message: string, tone: "info" | "error" = "info") => {
    setToast({ message, tone });
    if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
      toastTimerRef.current = null;
    }, 3600);
  }, []);

  const handleSaveExample = useCallback(async (target: QueryResponse) => {
    if (!target.sql.trim() || actionBusy) return;
    setActionBusy(true);
    try {
      await createExampleLive({
        question: target.question,
        sql_text: target.sql,
        dataset_ids: selectedDatasetIds,
        status: "published",
      });
      showToast("已收藏为标准样例（后续相似提问将优先参考）");
    } catch (error) {
      showToast(error instanceof Error ? error.message : "收藏标准样例失败", "error");
    } finally {
      setActionBusy(false);
    }
  }, [actionBusy, selectedDatasetIds, showToast]);

  const handlePinToDashboard = useCallback(async (target: QueryResponse) => {
    if (!target.sql.trim() || actionBusy) return;
    setActionBusy(true);
    try {
      const boards = await listDashboardsLive();
      let dashboardId = boards.data[0]?.id ?? "";
      let dashboardName = boards.data[0]?.name ?? "";
      if (!dashboardId) {
        const created = await createDashboardLive("默认看板", "从查数工作台钉选的分析卡片");
        dashboardId = created.data.id;
        dashboardName = created.data.name;
      }
      await addDashboardWidgetLive(dashboardId, {
        title: target.question.slice(0, 48) || "未命名卡片",
        question: target.question,
        sql_text: target.sql,
        dataset_ids: selectedDatasetIds,
        chart_hint: target.chart_hint,
      });
      setDashboardRefreshToken((token) => token + 1);
      showToast(`已钉选到看板「${dashboardName}」`);
    } catch (error) {
      showToast(error instanceof Error ? error.message : "钉选到看板失败", "error");
    } finally {
      setActionBusy(false);
    }
  }, [actionBusy, selectedDatasetIds, showToast]);

  function rememberQuery(question: string, status: "success" | "error", metrics?: HistoryMetrics) {
    const item = buildHistoryItem(question, status, metrics);
    setHistory((current) => {
      const nextHistory = [item, ...current.filter((entry) => entry.question !== item.question)].slice(0, HISTORY_LIMIT);
      saveHistory(nextHistory);
      return nextHistory;
    });
  }

  const submitQuery = useCallback(async (nextQuestion = question, nextPage = 1) => {
    const trimmed = nextQuestion.trim();
    if (!trimmed || inflightRef.current) return;
    if (!api.health?.database_ready || !api.health.llm_configured) {
      setQueryError("数据服务尚未就绪，请先确认 API Key 与 LLM 配置。");
      setQueryStatus("error");
      return;
    }

    setQuestion(trimmed);
    setQueryStatus("loading");
    setQueryError(null);
    setErrorCode(null);
    setRequestId(null);
    setPhase("schema");
    inflightRef.current = true;
    const controller = new AbortController();
    queryAbortRef.current = controller;
    let phaseIndex = 0;
    const phaseTimer = window.setInterval(() => {
      phaseIndex = Math.min(phaseIndex + 1, queryPhases.length - 1);
      setPhase(queryPhases[phaseIndex]);
    }, 650);

    try {
      const live = await runQueryV1Live(trimmed, nextPage, DEFAULT_PAGE_SIZE, selectedDatasetIds, controller.signal);
      if (controller.signal.aborted) return;
      const nextResult = toQueryResponse(live.data);
      setResult(nextResult);
      setRequestId(live.requestId);
      setPaging({ page: live.data.page, totalPages: live.data.total_pages, truncated: live.data.truncated });
      setQueryStatus("success");
      setPhase("complete");
      rememberQuery(trimmed, "success", { rowCount: nextResult.row_count, executionTime: nextResult.execution_time });
    } catch (error) {
      // P1-21/P2-52：调用方主动取消（切换数据集）静默处理，不提示也不写历史
      if (controller.signal.aborted) return;
      let code: string;
      let message: string;
      if (error instanceof V1ApiError) {
        code = error.code;
        message = error.message;
      } else {
        // P1-22：网络错误单独提示，与业务错误区分
        code = "NETWORK_ERROR";
        message = "网络错误：无法连接查询服务，请检查网络后重试。";
      }
      setQueryStatus("error");
      setQueryError(message);
      setErrorCode(code);
      // P2-51：失败条目不沿用上一次成功结果的行数/耗时
      rememberQuery(trimmed, "error");
    } finally {
      if (queryAbortRef.current === controller) {
        inflightRef.current = false;
        queryAbortRef.current = null;
      }
      window.clearInterval(phaseTimer);
      setPhase((current) => current === "execute" || current === "schema" || current === "generate" || current === "validate" ? "complete" : current);
    }
  }, [api.health, question, selectedDatasetIds]);

  const live = Boolean(api.health?.database_ready && api.health.llm_configured);
  // P1-22：401 时聚焦侧栏 Key 输入框并提示重新粘贴
  const authRequired = api.status === 401 || api.code === "AUTH_REQUIRED" || errorCode === "AUTH_REQUIRED";
  const singleDatasetLabel = selectedDatasetIds.length > 1
    ? `联合查询（${selectedDatasetIds.length} 张表）`
    : selectedDatasetIds[0] === "orders"
      ? "电商订单分析"
      : (datasets.find((d) => d.id === selectedDatasetIds[0])?.name ?? api.schema?.table_name ?? selectedDatasetIds[0]);

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand"><BrandMark /><strong>DataQuery</strong><span>Copilot</span></div>
        <div className="topbar__context"><span>工作区</span><i>/</i><strong>{singleDatasetLabel}</strong></div>
        <div className="topbar__actions">
          <span className={`connection-pill ${api.error || !live ? "is-offline" : ""}`}><i />{api.error ? apiErrorLabel(api.code) : live ? "API 已连接" : "等待配置"}</span>
          <button className="icon-button" type="button" onClick={() => setTheme((current) => current === "dark" ? "light" : "dark")} aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"} title={theme === "dark" ? "浅色主题" : "深色主题"}><ThemeIcon /></button>
          <a className="icon-button" href="https://github.com/LBStruggleee/DataQuery-Copilot" target="_blank" rel="noreferrer" aria-label="打开 GitHub 仓库" title="打开 GitHub 仓库"><GithubIcon /></a>
          <div className="avatar" aria-label="用户 LB">LB</div>
        </div>
      </header>

      <div className={`workspace ${view === "query" ? "" : "workspace--wide"}`}>
        <Sidebar api={api} history={history} onHistorySelect={(item) => { setView("query"); void submitQuery(item.question); }} onRefresh={() => void refreshOverview()} apiKey={apiKey} onApiKeyChange={changeApiKey} authRequired={authRequired} datasets={datasets} selectedDatasetIds={selectedDatasetIds} onSelectedDatasetsChange={changeSelectedDatasets} onSaveRelations={saveRelations} onUploadFile={(file) => void uploadFile(file)} />
        <main className="main-stage">
          <nav className="workspace-switcher" aria-label="工作区模式">
            <button
              type="button"
              className={view === "query" ? "is-active" : ""}
              aria-current={view === "query" ? "page" : undefined}
              onClick={() => setView("query")}
            >
              查数工作台
            </button>
            <button
              type="button"
              className={view === "dashboards" ? "is-active" : ""}
              aria-current={view === "dashboards" ? "page" : undefined}
              onClick={() => setView("dashboards")}
            >
              看板视图
            </button>
            <button
              type="button"
              className={view === "reports" ? "is-active" : ""}
              aria-current={view === "reports" ? "page" : undefined}
              onClick={() => setView("reports")}
            >
              分析报告
            </button>
          </nav>

          {view === "query" && (
            <>
              <QueryComposer question={question} status={queryStatus} phase={phase} live={live} onQuestionChange={setQuestion} onSubmit={() => void submitQuery()} />
              <ResultsPanel
                result={result}
                status={queryStatus}
                phase={phase}
                error={queryError}
                paging={paging}
                onPageChange={(page) => void submitQuery(question, page)}
                errorCode={errorCode}
                onSaveExample={handleSaveExample}
                onPinToDashboard={handlePinToDashboard}
                actionBusy={actionBusy}
              />
            </>
          )}
          {view === "dashboards" && (
            <DashboardPanel
              selectedDatasetIds={selectedDatasetIds}
              refreshToken={dashboardRefreshToken}
              onNotify={showToast}
            />
          )}
          {view === "reports" && (
            <ReportPanel
              selectedDatasetIds={selectedDatasetIds}
              onNotify={showToast}
            />
          )}
        </main>
        {view === "query" && (
          <Inspector api={api} result={result} status={queryStatus} phase={phase} error={queryError} requestId={requestId} />
        )}
      </div>
      {toast && (
        <div
          className={`preview-notice ${toast.tone === "error" ? "preview-notice--error" : ""}`}
          role="status"
          aria-live="polite"
        >
          {toast.message}
        </div>
      )}
    </div>
  );
}
