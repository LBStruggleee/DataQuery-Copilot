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
