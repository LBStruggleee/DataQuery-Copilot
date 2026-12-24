/**
 * 契约源：后端 api/models.py（OpenAPI）。
 * 本文件为生成产物快照，勿手改业务逻辑；契约变更时重新生成。
 */
export const API_VERSION = "v1" as const;

export type ErrorCode =
  | "INVALID_QUESTION"
  | "SQL_REJECTED"
  | "UNANSWERABLE_QUESTION"
  | "TABLE_NOT_FOUND"
  | "QUERY_TIMEOUT"
  | "RESULT_TRUNCATED"
  | "SERVICE_UNAVAILABLE"
  | "QUERY_FAILED"
  | "AUTH_REQUIRED"
  | "RATE_LIMITED"
  | "UPLOAD_REJECTED";

export interface ApiEnvelope<T> {
  version: typeof API_VERSION;
  code: "OK" | ErrorCode;
  message: string;
  data: T | null;
  request_id: string;
}

export interface QueryTrace {
  matched_glossary?: Array<Record<string, unknown>>;
  matched_examples?: Array<Record<string, unknown>>;
  guard_events?: Array<string | Record<string, unknown>>;
  probe_events?: Array<string | Record<string, unknown>>;
  fanout_events?: Array<string | Record<string, unknown>>;
  stage_timings_ms?: Record<string, number>;
}

export interface V1QueryData {
  question: string;
  sql: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  page: number;
  page_size: number;
  total_pages: number;
  truncated: boolean;
  chart_hint: "bar" | "line" | "pie" | "scatter" | "table";
  execution_time: number;
  valid: boolean;
  retries: number;
  from_cache: boolean;
  tables_used?: string[];
  fanout_warning?: string | null;
  trace?: QueryTrace | null;
}

export interface DatasetInfo {
  id: string;
  name: string;
  table_name: string;
  rows: number;
  created_at: string;
  group_id?: string | null;
}

export interface TableRelationInput {
  left_dataset_id: string;
  left_col: string;
  right_dataset_id: string;
  right_col: string;
  cardinality: "1:1" | "1:N" | "N:1" | "M:N";
  source?: "fk" | "inferred" | "manual";
}

export interface TableRelation {
  id: string;
  left_dataset_id: string;
  left_col: string;
  right_dataset_id: string;
  right_col: string;
  cardinality: string;
  source: string;
  updated_at: string;
}

export interface WorkspaceColumnInfo {
  name: string;
  type: string;
  is_unique?: boolean;
  is_all_null?: boolean;
}

export interface WorkspaceTableSchema {
  dataset_id: string;
  name: string;
  table_name: string;
  row_count: number;
  columns: WorkspaceColumnInfo[];
}

export interface GlossaryItem {
  id: string;
  dataset_id: string;
  term: string;
  definition: string;
  sql_expr: string;
  updated_at: string;
  status?: "draft" | "published";
  synonyms?: string;
  rule_type?: "metric" | "filter_rule";
}

export interface WorkspaceSchemaData {
  tables: WorkspaceTableSchema[];
  relations: TableRelation[];
  glossary: GlossaryItem[];
}

export interface DatasetImportData {
  group_id: string;
  datasets: DatasetInfo[];
  relations: TableRelation[];
}

export interface DeleteResult {
  deleted: boolean;
  id: string;
}

export interface VerifiedExampleItem {
  id: string;
  question: string;
  sql_text: string;
  dataset_ids: string[];
  status: "draft" | "published";
  use_count?: number;
  updated_at: string;
}

export interface VerifiedExampleInput {
  question: string;
  sql_text: string;
  dataset_ids: string[];
  status?: "draft" | "published";
}

export interface DashboardSummary {
  id: string;
  name: string;
  description: string;
  widget_count: number;
  created_at: string;
  updated_at: string;
}

export interface DashboardWidget {
  id: string;
  dashboard_id: string;
  title: string;
  question: string;
  sql_text: string;
  dataset_ids: string[];
  table_names?: string[];
  chart_hint: string;
  position: number;
  created_at?: string;
  updated_at?: string;
}

export interface DashboardWidgetInput {
  title: string;
  question: string;
  sql_text: string;
  dataset_ids: string[];
  chart_hint?: string;
}

export interface DashboardDetail {
  id: string;
  name: string;
  description: string;
  widgets: DashboardWidget[];
  created_at: string;
  updated_at: string;
}

export interface DashboardRefreshWidget {
  widget_id: string;
  title: string;
  sql_text: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  truncated: boolean;
  chart_hint: string;
  execution_time: number;
  error: string | null;
}

export interface DashboardRefreshResult {
  dashboard_id: string;
  name: string;
  refreshed_at: string;
  widgets: DashboardRefreshWidget[];
}

export interface ReportPlanResult {
  question: string;
  sub_questions: string[];
  plan_mode?: "llm" | "fallback";
  fallback_reason?: string | null;
}

export interface ReportArtifact {
  artifact_id: string;
  sub_question: string;
  sql: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  truncated: boolean;
  chart_hint: string;
  execution_time: number;
  tables_used: string[];
  error: string | null;
  trace?: QueryTrace | null;
}

export interface ReportSection {
  section_id: string;
  heading: string;
  summary: string;
  artifact_ids: string[];
  key_metrics: Array<Record<string, unknown>>;
}

export interface EvidenceCheckResult {
  verified: boolean;
  total_claims: number;
  verified_claims: number;
  unverified_numbers: string[];
  warnings: string[];
}

export interface ReportDocument {
  report_id: string;
  revision: number;
  title: string;
  question: string;
  dataset_ids: string[];
  created_at: string;
  sections: ReportSection[];
  artifacts: ReportArtifact[];
  evidence_check: EvidenceCheckResult;
  generation_mode?: "llm" | "fallback";
  fallback_reason?: string | null;
}

export interface ReportSummary {
  report_id?: string;
  id?: string;
  title: string;
  question: string;
  dataset_ids: string[];
  revision: number;
  created_at: string;
}

export interface ReportMarkdownResult {
  report_id: string;
  markdown: string;
}
