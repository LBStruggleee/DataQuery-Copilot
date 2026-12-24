/** v1 真实客户端：统一解信封、按码抛错、分页参数钳制。 */
import type { HealthStatus, QualityInfo, QueryResponse, SchemaInfo } from "../types";
import type {
  ApiEnvelope,
  DashboardDetail,
  DashboardRefreshResult,
  DashboardSummary,
  DashboardWidget,
  DashboardWidgetInput,
  DatasetImportData,
  DatasetInfo,
  DeleteResult,
  ErrorCode,
  ReportDocument,
  ReportMarkdownResult,
  ReportPlanResult,
  ReportSummary,
  TableRelation,
  TableRelationInput,
  V1QueryData,
  VerifiedExampleInput,
  VerifiedExampleItem,
  WorkspaceSchemaData,
  WorkspaceTableSchema,
} from "./types";

const V1_BASE = `${(import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/$/, "")}/api/v1`;

export const API_KEY_STORAGE_KEY = "dqc_api_key";

/** 从 localStorage 读 Key（读不到返回空对象，不抛异常）。 */
export function readApiKey(): Record<string, string> {
  try {
    const key = localStorage.getItem(API_KEY_STORAGE_KEY);
    return key ? { "X-API-Key": key } : {};
  } catch {
    return {};
  }
}

export class V1ApiError extends Error {
  code: ErrorCode | "UNKNOWN";
  status: number;
  requestId: string | null;

  constructor(code: ErrorCode | "UNKNOWN", message: string, status: number, requestId: string | null) {
    super(message);
    this.name = "V1ApiError";
    this.code = code;
    this.status = status;
    this.requestId = requestId;
  }
}

/** P1-23：所有请求统一 30s 超时，避免后端挂起时前端永远停在加载态。 */
export const REQUEST_TIMEOUT_MS = 30_000;
/** OPT-16：多步报告规划与生成涉及多次 LLM 调用，单独放宽超时阈值。 */
export const REPORT_PLAN_TIMEOUT_MS = 75_000;
export const REPORT_GENERATE_TIMEOUT_MS = 240_000;

function isAbortLike(error: unknown): boolean {
  const name = error instanceof Error ? error.name : "";
  return name === "AbortError" || name === "TimeoutError";
}

export async function fetchEnvelope<T>(
  path: string, init?: RequestInit, timeoutMs: number = REQUEST_TIMEOUT_MS,
): Promise<{ data: T; requestId: string }> {
  const merged: RequestInit = {
    ...init,
    headers: { ...readApiKey(), ...((init?.headers ?? {}) as Record<string, string>) },
  };
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  merged.signal = init?.signal ? AbortSignal.any([init.signal, timeoutSignal]) : timeoutSignal;

  let response: Response;
  let payload: ApiEnvelope<T> | null = null;
  try {
    response = await fetch(`${V1_BASE}${path}`, merged);
  } catch (error) {
    // 调用方主动取消（切换数据集/组件卸载）→ 原样上抛，由调用方按 AbortError 静默处理
    if (init?.signal?.aborted) throw error;
    // 超时（AbortSignal.timeout 触发）→ 映射为契约中的 QUERY_TIMEOUT 明确错误
    if (isAbortLike(error)) {
      throw new V1ApiError("QUERY_TIMEOUT", `请求超过 ${Math.round(timeoutMs / 1000)} 秒无响应，已中止`, 0, null);
    }
    // 其他网络错误（断网等）原样上抛
    throw error;
  }
  try {
    payload = (await response.json()) as ApiEnvelope<T> | null;
  } catch (error) {
    if (init?.signal?.aborted) throw error;
    if (isAbortLike(error)) {
      throw new V1ApiError("QUERY_TIMEOUT", `请求超过 ${Math.round(timeoutMs / 1000)} 秒无响应，已中止`, 0, null);
    }
    // JSON 解析失败 → 保持原有行为：payload=null → 下面的 UNKNOWN 分支
  }
  if (!payload || payload.version !== "v1" || typeof payload.code !== "string") {
    throw new V1ApiError("UNKNOWN", "v1 服务返回了无法识别的响应", response.status, null);
  }
  if (!response.ok || payload.code !== "OK" || payload.data === null) {
    throw new V1ApiError(
      (payload.code as ErrorCode) ?? "UNKNOWN",
      payload.message || "v1 服务请求失败",
      response.status,
      payload.request_id ?? null,
    );
  }
  return { data: payload.data, requestId: payload.request_id };
}

export const DEFAULT_DATASET_ID = "orders";

export const DEFAULT_PAGE_SIZE = 10;

export function buildQueryBody(
  question: string,
  page: number,
  pageSize: number,
  dataset?: string | string[],
) {
  const body: Record<string, unknown> = {
    question,
    clean_result: true,
    max_retries: 2,
    page: Math.max(1, Math.floor(page) || 1),
    page_size: Math.min(50, Math.max(1, Math.floor(pageSize) || 10)),
  };
  if (Array.isArray(dataset)) {
    const unique = Array.from(new Set(dataset.map((d) => d.trim()).filter(Boolean)));
    if (unique.length === 1) {
      if (unique[0] !== DEFAULT_DATASET_ID) body.dataset = unique[0];
    } else if (unique.length >= 2) {
      body.datasets = unique.slice(0, 10);
    }
  } else if (dataset && dataset !== DEFAULT_DATASET_ID) {
    body.dataset = dataset;
  }
  return body;
}

function datasetParam(dataset?: string): string {
  return dataset && dataset !== DEFAULT_DATASET_ID ? `?dataset=${encodeURIComponent(dataset)}` : "";
}

export async function loadWorkspaceOverviewV1Live(signal?: AbortSignal, dataset?: string): Promise<{
  health: HealthStatus; schema: SchemaInfo; quality: QualityInfo;
}> {
  const suffix = datasetParam(dataset);
  const [health, schema, quality] = await Promise.all([
    fetchEnvelope<HealthStatus>("/health", { signal }),
    fetchEnvelope<SchemaInfo>(`/schema${suffix}`, { signal }),
    fetchEnvelope<QualityInfo>(`/quality${suffix}`, { signal }),
  ]);
  return { health: health.data, schema: schema.data, quality: quality.data };
}

export async function loadWorkspaceMultiOverviewV1Live(
  signal?: AbortSignal,
  datasetIds?: string[],
): Promise<{
  health: HealthStatus;
  schema: SchemaInfo;
  quality: QualityInfo;
  workspaceTables: WorkspaceTableSchema[];
  relations: TableRelation[];
}> {
  const unique = Array.from(new Set((datasetIds ?? [DEFAULT_DATASET_ID]).map((d) => d.trim()).filter(Boolean)));
  const activeIds = unique.length > 0 ? unique.slice(0, 10) : [DEFAULT_DATASET_ID];
  const primaryId = activeIds[0];
  const wsQuery = `?datasets=${encodeURIComponent(activeIds.join(","))}`;
  const [health, wsSchema, quality] = await Promise.all([
    fetchEnvelope<HealthStatus>("/health", { signal }),
    fetchEnvelope<WorkspaceSchemaData>(`/workspace/schema${wsQuery}`, { signal }),
    fetchEnvelope<QualityInfo>(`/quality${datasetParam(primaryId)}`, { signal }),
  ]);
  const primaryTable = wsSchema.data.tables[0];
  const fallbackSchema: SchemaInfo = primaryTable
    ? {
        table_name: primaryTable.table_name,
        columns: primaryTable.columns.map((c) => ({ name: c.name, type: c.type })),
      }
    : { table_name: "orders", columns: [] };
  return {
    health: health.data,
    schema: fallbackSchema,
    quality: quality.data,
    workspaceTables: wsSchema.data.tables,
    relations: wsSchema.data.relations,
  };
}

export async function runQueryV1Live(
  question: string, page: number, pageSize: number, dataset?: string | string[], signal?: AbortSignal,
): Promise<{ data: V1QueryData; requestId: string }> {
  return fetchEnvelope<V1QueryData>("/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(buildQueryBody(question, page, pageSize, dataset)),
    signal,
  });
}

export async function listDatasetsLive(signal?: AbortSignal): Promise<{ data: DatasetInfo[]; requestId: string }> {
  return fetchEnvelope<DatasetInfo[]>("/datasets", { signal });
}

export async function uploadDatasetLive(file: File, signal?: AbortSignal): Promise<{ data: DatasetInfo; requestId: string }> {
  const form = new FormData();
  form.append("file", file, file.name);
  return fetchEnvelope<DatasetInfo>("/datasets", { method: "POST", body: form, signal });
}

export async function uploadDatasetBatchLive(
  file: File, signal?: AbortSignal,
): Promise<{ data: DatasetImportData; requestId: string }> {
  const form = new FormData();
  form.append("file", file, file.name);
  return fetchEnvelope<DatasetImportData>("/datasets/import", { method: "POST", body: form, signal });
}

export async function getRelationsLive(
  datasetIds?: string[], signal?: AbortSignal,
): Promise<{ data: TableRelation[]; requestId: string }> {
  const unique = Array.from(new Set((datasetIds ?? []).map((d) => d.trim()).filter(Boolean)));
  const suffix = unique.length > 0 ? `?datasets=${encodeURIComponent(unique.join(","))}` : "";
  return fetchEnvelope<TableRelation[]>(`/relations${suffix}`, { signal });
}

export async function saveRelationsLive(
  items: TableRelationInput[], scopeDatasets?: string[], signal?: AbortSignal,
): Promise<{ data: TableRelation[]; requestId: string }> {
  return fetchEnvelope<TableRelation[]>("/relations", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items, scope_datasets: scopeDatasets ?? null }),
    signal,
  });
}

/** v1 数据 → 界面用的 QueryResponse。 */
export function toQueryResponse(data: V1QueryData): QueryResponse {
  return {
    question: data.question,
    sql: data.sql,
    columns: data.columns,
    rows: data.rows,
    row_count: data.row_count,
    chart_hint: data.chart_hint,
    execution_time: data.execution_time,
    valid: data.valid,
    retries: data.retries,
    from_cache: data.from_cache,
    error: null,
    tables_used: data.tables_used ?? [],
    fanout_warning: data.fanout_warning ?? null,
    trace: data.trace ?? null,
  };
}

function buildDatasetScopePayload(datasetIds?: string[]): { dataset?: string; datasets?: string[] } {
  const unique = Array.from(new Set((datasetIds ?? []).map((id) => id.trim()).filter(Boolean)));
  if (unique.length === 1) return { dataset: unique[0] };
  if (unique.length >= 2) return { datasets: unique.slice(0, 10) };
  return {};
}

export async function listExamplesLive(
  datasetIds?: string[],
  status?: "draft" | "published",
  signal?: AbortSignal,
): Promise<{ data: VerifiedExampleItem[]; requestId: string }> {
  const params = new URLSearchParams();
  const unique = Array.from(new Set((datasetIds ?? []).map((id) => id.trim()).filter(Boolean)));
  if (unique.length > 0) params.set("datasets", unique.join(","));
  if (status) params.set("status", status);
  const query = params.toString();
  return fetchEnvelope<VerifiedExampleItem[]>(`/examples${query ? `?${query}` : ""}`, { signal });
}

export async function createExampleLive(
  input: VerifiedExampleInput,
  signal?: AbortSignal,
): Promise<{ data: VerifiedExampleItem; requestId: string }> {
  return fetchEnvelope<VerifiedExampleItem>("/examples", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
    signal,
  });
}

export async function deleteExampleLive(
  exampleId: string,
  signal?: AbortSignal,
): Promise<{ data: DeleteResult; requestId: string }> {
  return fetchEnvelope<DeleteResult>(`/examples/${encodeURIComponent(exampleId)}`, {
    method: "DELETE",
    signal,
  });
}

export async function listDashboardsLive(
  signal?: AbortSignal,
): Promise<{ data: DashboardSummary[]; requestId: string }> {
  return fetchEnvelope<DashboardSummary[]>("/dashboards", { signal });
}

export async function createDashboardLive(
  name: string,
  description = "",
  signal?: AbortSignal,
): Promise<{ data: DashboardDetail; requestId: string }> {
  return fetchEnvelope<DashboardDetail>("/dashboards", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, description }),
    signal,
  });
}

export async function getDashboardLive(
  dashboardId: string,
  signal?: AbortSignal,
): Promise<{ data: DashboardDetail; requestId: string }> {
  return fetchEnvelope<DashboardDetail>(`/dashboards/${encodeURIComponent(dashboardId)}`, { signal });
}

export async function deleteDashboardLive(
  dashboardId: string,
  signal?: AbortSignal,
): Promise<{ data: DeleteResult; requestId: string }> {
  return fetchEnvelope<DeleteResult>(`/dashboards/${encodeURIComponent(dashboardId)}`, {
    method: "DELETE",
    signal,
  });
}

export async function addDashboardWidgetLive(
  dashboardId: string,
  input: DashboardWidgetInput,
  signal?: AbortSignal,
): Promise<{ data: DashboardWidget; requestId: string }> {
  return fetchEnvelope<DashboardWidget>(`/dashboards/${encodeURIComponent(dashboardId)}/widgets`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
    signal,
  });
}

export async function deleteDashboardWidgetLive(
  dashboardId: string,
  widgetId: string,
  signal?: AbortSignal,
): Promise<{ data: DeleteResult; requestId: string }> {
  return fetchEnvelope<DeleteResult>(
    `/dashboards/${encodeURIComponent(dashboardId)}/widgets/${encodeURIComponent(widgetId)}`,
    { method: "DELETE", signal },
  );
}

export async function refreshDashboardLive(
  dashboardId: string,
  signal?: AbortSignal,
): Promise<{ data: DashboardRefreshResult; requestId: string }> {
  return fetchEnvelope<DashboardRefreshResult>(
    `/dashboards/${encodeURIComponent(dashboardId)}/refresh`,
    { method: "POST", signal },
  );
}

export async function planReportLive(
  question: string,
  datasetIds?: string[],
  signal?: AbortSignal,
): Promise<{ data: ReportPlanResult; requestId: string }> {
  return fetchEnvelope<ReportPlanResult>("/reports/plan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, ...buildDatasetScopePayload(datasetIds) }),
    signal,
  }, REPORT_PLAN_TIMEOUT_MS);
}

export async function createReportLive(
  input: { question: string; title?: string; sub_questions?: string[]; datasetIds?: string[] },
  signal?: AbortSignal,
): Promise<{ data: ReportDocument; requestId: string }> {
  const payload: Record<string, unknown> = {
    question: input.question,
    ...buildDatasetScopePayload(input.datasetIds),
  };
  if (input.title?.trim()) payload.title = input.title.trim();
  if (input.sub_questions && input.sub_questions.length > 0) payload.sub_questions = input.sub_questions;
  return fetchEnvelope<ReportDocument>("/reports", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  }, REPORT_GENERATE_TIMEOUT_MS);
}

export async function listReportsLive(
  signal?: AbortSignal,
): Promise<{ data: ReportSummary[]; requestId: string }> {
  return fetchEnvelope<ReportSummary[]>("/reports", { signal });
}

export async function getReportLive(
  reportId: string,
  signal?: AbortSignal,
): Promise<{ data: ReportDocument; requestId: string }> {
  return fetchEnvelope<ReportDocument>(`/reports/${encodeURIComponent(reportId)}`, { signal });
}

export async function getReportMarkdownLive(
  reportId: string,
  signal?: AbortSignal,
): Promise<{ data: ReportMarkdownResult; requestId: string }> {
  return fetchEnvelope<ReportMarkdownResult>(`/reports/${encodeURIComponent(reportId)}/markdown`, { signal });
}
