"""Pydantic models exposed by the HTTP API."""

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database_ready: bool
    llm_configured: bool


class ColumnInfo(BaseModel):
    name: str
    type: str


class SchemaResponse(BaseModel):
    table_name: str
    columns: list[ColumnInfo]


class QualityResponse(BaseModel):
    table_name: str
    # P2-25：质量统计实际扫描的行数——大表仅采样前 10000 行，用该字段显式标注
    sampled_rows: int
    total_rows: int
    total_columns: int
    missing_values: dict[str, int]
    duplicates: int
    column_types: dict[str, str]


DataT = TypeVar("DataT")


class ApiEnvelope(BaseModel, Generic[DataT]):
    """统一响应信封：所有 /api/v1/* 接口的唯一外层。"""

    version: Literal["v1"] = "v1"
    code: str
    message: str = "ok"
    data: DataT | None = None
    request_id: str


class QueryRequestV1(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    clean_result: bool = True
    max_retries: int = Field(default=2, ge=0, le=3)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=10, ge=1, le=50)
    dataset: str | None = Field(default=None, description="数据集 id，缺省为默认 orders 表")
    datasets: list[str] | None = Field(
        default=None, max_length=10, description="多表联合查询的数据集 ID 列表（最多 10 张）"
    )


class DatasetInfo(BaseModel):
    id: str
    name: str
    table_name: str
    rows: int
    created_at: str
    group_id: str | None = None


class MetricsData(BaseModel):
    requests_total: int
    errors_total: int
    query_requests: int
    uptime_seconds: float


class QueryDataV1(BaseModel):
    question: str
    sql: str
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    page: int
    page_size: int
    total_pages: int
    truncated: bool
    chart_hint: Literal["bar", "line", "pie", "scatter", "table"]
    execution_time: float
    valid: bool
    retries: int
    from_cache: bool
    tables_used: list[str] = Field(default_factory=list)
    fanout_warning: str | None = None


class GlossaryItemInput(BaseModel):
    term: str
    definition: str
    sql_expr: str = ""


class GlossaryUpdateRequest(BaseModel):
    items: list[GlossaryItemInput] = Field(default_factory=list)


class GlossaryItem(BaseModel):
    id: str
    dataset_id: str
    term: str
    definition: str
    sql_expr: str
    updated_at: str


class TableRelationInput(BaseModel):
    left_dataset_id: str
    left_col: str
    right_dataset_id: str
    right_col: str
    cardinality: Literal["1:1", "1:N", "N:1", "M:N"] = "N:1"
    source: Literal["fk", "inferred", "manual"] = "manual"


class TableRelationItem(BaseModel):
    id: str
    left_dataset_id: str
    left_col: str
    right_dataset_id: str
    right_col: str
    cardinality: str
    source: str
    updated_at: str


class RelationsUpdateRequest(BaseModel):
    items: list[TableRelationInput] = Field(default_factory=list)
    scope_datasets: list[str] | None = Field(default=None, max_length=10)


class WorkspaceColumnInfo(BaseModel):
    name: str
    type: str
    is_unique: bool = False
    is_all_null: bool = False


class WorkspaceTableSchema(BaseModel):
    dataset_id: str
    name: str
    table_name: str
    row_count: int
    columns: list[WorkspaceColumnInfo]


class WorkspaceSchemaData(BaseModel):
    tables: list[WorkspaceTableSchema]
    relations: list[TableRelationItem]
    glossary: list[GlossaryItem]


class DatasetImportResult(BaseModel):
    group_id: str
    datasets: list[DatasetInfo]
    relations: list[TableRelationItem]
