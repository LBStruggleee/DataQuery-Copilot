import { useEffect, useMemo, useRef, useState } from "react";

import { DatabaseIcon, RefreshIcon, SearchIcon, TableIcon } from "../icons";
import type { DatasetInfo, TableRelationInput, WorkspaceTableSchema } from "../apiV1/types";
import type { ApiState, QueryHistoryItem } from "../types";
import { StatusDot } from "./StatusDot";

type Props = {
  api: ApiState;
  history: QueryHistoryItem[];
  onHistorySelect: (item: QueryHistoryItem) => void;
  onRefresh: () => void;
  apiKey: string;
  onApiKeyChange: (key: string) => void;
  /** P1-22：401 时为 true，聚焦 Key 输入框并提示重新粘贴 */
  authRequired?: boolean;
  datasets: DatasetInfo[];
  selectedDatasetIds: string[];
  onSelectedDatasetsChange: (ids: string[]) => void;
  onSaveRelations?: (items: TableRelationInput[]) => Promise<void> | void;
  onUploadFile: (file: File) => void;
};

const defaultDatasetOption: DatasetInfo = {
  id: "orders", name: "电商订单样本（默认）", table_name: "orders", rows: 0, created_at: "",
};

const fallbackColumns = [
  ["order_id", "INTEGER"], ["order_date", "TEXT"], ["category", "TEXT"],
  ["product", "TEXT"], ["amount", "REAL"], ["quantity", "INTEGER"],
  ["user_id", "TEXT"], ["region", "TEXT"], ["payment_method", "TEXT"],
  ["order_status", "TEXT"],
];

const continuousNumericTypes = new Set(["REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL"]);

function shouldShowUniqueBadge(column: { type: string; is_unique?: boolean }): boolean {
  if (!column.is_unique) return false;
  return !continuousNumericTypes.has(column.type.trim().toUpperCase());
}

export function Sidebar({
  api,
  history,
  onHistorySelect,
  onRefresh,
  apiKey,
  onApiKeyChange,
  authRequired = false,
  datasets,
  selectedDatasetIds,
  onSelectedDatasetsChange,
  onSaveRelations,
  onUploadFile,
}: Props) {
  const [columnQuery, setColumnQuery] = useState("");
  const [multiMode, setMultiMode] = useState(selectedDatasetIds.length > 1);
  const [showRelForm, setShowRelForm] = useState(false);
  const [relLeftDs, setRelLeftDs] = useState("");
  const [relLeftCol, setRelLeftCol] = useState("");
  const [relRightDs, setRelRightDs] = useState("");
  const [relRightCol, setRelRightCol] = useState("");
  const [relCard, setRelCard] = useState<"N:1" | "1:N" | "1:1" | "M:N">("N:1");
  const searchRef = useRef<HTMLInputElement>(null);
  const keyInputRef = useRef<HTMLInputElement>(null);

  const primaryDatasetId = selectedDatasetIds[0] ?? "orders";
  const datasetOptions = datasets.some((d) => d.id === "orders") ? datasets : [defaultDatasetOption, ...datasets];
  const datasetNameMap = useMemo(
    () => new Map(datasetOptions.map((d) => [d.id, d.name])),
    [datasetOptions],
  );

  const workspaceTables = useMemo<WorkspaceTableSchema[]>(() => {
    if (api.workspaceTables && api.workspaceTables.length > 0) {
      return api.workspaceTables;
    }
    const cols = api.schema?.columns ?? fallbackColumns.map(([name, type]) => ({ name, type }));
    return [{
      dataset_id: primaryDatasetId,
      name: datasetNameMap.get(primaryDatasetId) ?? api.schema?.table_name ?? "orders",
      table_name: api.schema?.table_name ?? "orders",
      row_count: api.quality?.total_rows ?? 0,
      columns: cols.map((c) => ({ name: c.name, type: c.type })),
    }];
  }, [api.quality?.total_rows, api.schema, api.workspaceTables, datasetNameMap, primaryDatasetId]);

  const filteredTables = useMemo(() => {
    const needle = columnQuery.trim().toLowerCase();
    return workspaceTables.map((tbl) => ({
      ...tbl,
      columns: needle
        ? tbl.columns.filter((c) => `${tbl.name} ${tbl.table_name} ${c.name} ${c.type}`.toLowerCase().includes(needle))
        : tbl.columns,
    }));
  }, [columnQuery, workspaceTables]);

  const totalMatchedCols = filteredTables.reduce((sum, tbl) => sum + tbl.columns.length, 0);
  const totalSelectedRows = workspaceTables.reduce((sum, tbl) => sum + (tbl.row_count || 0), 0);
  const totalColumnsCount = workspaceTables.reduce((sum, tbl) => sum + tbl.columns.length, 0);
  const tableCount = datasetOptions.length;
  const relations = api.relations ?? [];

  useEffect(() => {
    if (selectedDatasetIds.length > 1) setMultiMode(true);
  }, [selectedDatasetIds.length]);

  useEffect(() => {
    if (workspaceTables.length >= 2) {
      const first = workspaceTables[0];
      const second = workspaceTables[1];
      setRelLeftDs((cur) => (workspaceTables.some((t) => t.dataset_id === cur) ? cur : first.dataset_id));
      setRelRightDs((cur) => (workspaceTables.some((t) => t.dataset_id === cur) ? cur : second.dataset_id));
    }
  }, [workspaceTables]);

  const leftCols = workspaceTables.find((t) => t.dataset_id === relLeftDs)?.columns ?? [];
  const rightCols = workspaceTables.find((t) => t.dataset_id === relRightDs)?.columns ?? [];

  useEffect(() => {
    if (leftCols.length > 0 && !leftCols.some((c) => c.name === relLeftCol)) {
      setRelLeftCol(leftCols[0].name);
    }
  }, [leftCols, relLeftCol]);

  useEffect(() => {
    if (rightCols.length > 0 && !rightCols.some((c) => c.name === relRightCol)) {
      setRelRightCol(rightCols[0].name);
    }
  }, [rightCols, relRightCol]);

  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      const target = event.target as HTMLElement;
      if (event.key === "/" && !["INPUT", "TEXTAREA"].includes(target.tagName)) {
        event.preventDefault();
        searchRef.current?.focus();
      }
    }
    window.addEventListener("keydown", focusSearch);
    return () => window.removeEventListener("keydown", focusSearch);
  }, []);

  useEffect(() => {
    // P1-22：Key 失效（401）时自动聚焦输入框，引导重新粘贴
    if (authRequired) keyInputRef.current?.focus();
  }, [authRequired]);

  function toggleDatasetSelection(id: string) {
    if (selectedDatasetIds.includes(id)) {
      if (selectedDatasetIds.length <= 1) return;
      onSelectedDatasetsChange(selectedDatasetIds.filter((item) => item !== id));
    } else if (selectedDatasetIds.length < 10) {
      onSelectedDatasetsChange([...selectedDatasetIds, id]);
    }
  }

  function toRelationInputs(list: typeof relations): TableRelationInput[] {
    return list.map((r) => ({
      left_dataset_id: r.left_dataset_id,
      left_col: r.left_col,
      right_dataset_id: r.right_dataset_id,
      right_col: r.right_col,
      cardinality: (["1:1", "1:N", "N:1", "M:N"].includes(r.cardinality) ? r.cardinality : "N:1") as TableRelationInput["cardinality"],
      source: (["fk", "inferred", "manual"].includes(r.source) ? r.source : "manual") as TableRelationInput["source"],
    }));
  }

  async function handleRemoveRelation(relId: string) {
    if (!onSaveRelations) return;
    const remaining = relations.filter((r) => r.id !== relId);
    await onSaveRelations(toRelationInputs(remaining));
  }

  async function handleAddRelation() {
    if (!onSaveRelations || !relLeftDs || !relRightDs || !relLeftCol || !relRightCol || relLeftDs === relRightDs) return;
    const next: TableRelationInput[] = [
      ...toRelationInputs(relations),
      {
        left_dataset_id: relLeftDs,
        left_col: relLeftCol,
        right_dataset_id: relRightDs,
        right_col: relRightCol,
        cardinality: relCard,
        source: "manual",
      },
    ];
    await onSaveRelations(next);
    setShowRelForm(false);
  }

  const displayRowCount = selectedDatasetIds.length > 1
    ? totalSelectedRows
    : (typeof api.quality?.total_rows === "number" ? api.quality.total_rows : totalSelectedRows || null);
  const displayColCount = selectedDatasetIds.length > 1
    ? totalColumnsCount
    : (typeof api.quality?.total_columns === "number" ? api.quality.total_columns : totalColumnsCount || null);

  return (
    <aside className="sidebar panel-boundary">
      <section className="sidebar-section sidebar-section--dataset">
        <div className="section-heading">
          <div className="section-label">数据源</div>
          {datasetOptions.length >= 2 && (
            <button
              type="button"
              className={`multi-toggle ${multiMode ? "is-active" : ""}`}
              onClick={() => setMultiMode((v) => !v)}
            >
              {multiMode ? `多表 (${selectedDatasetIds.length}/10)` : "多表联查"}
            </button>
          )}
        </div>
        <div className="dataset-card">
          <div className="dataset-card__icon"><DatabaseIcon /></div>
          <div className="dataset-card__copy">
            <strong title={selectedDatasetIds.length > 1 ? `已选 ${selectedDatasetIds.length} 张关联表` : (datasetNameMap.get(primaryDatasetId) ?? "电商订单样本")}>
              {selectedDatasetIds.length > 1 ? `已选 ${selectedDatasetIds.length} 张关联表` : (datasetNameMap.get(primaryDatasetId) ?? "电商订单样本")}
            </strong>
            <span>{workspaceTables.map((t) => t.table_name).join(", ")}</span>
          </div>
          <span className="dataset-card__meta">{selectedDatasetIds.length > 1 ? "JOIN" : "SQLite"}</span>
        </div>
        <div className="dataset-stats">
          <div><strong>{typeof displayRowCount === "number" && displayRowCount > 0 ? displayRowCount.toLocaleString() : "—"}</strong><span>行数据</span></div>
          <div><strong>{typeof displayColCount === "number" && displayColCount > 0 ? displayColCount : "—"}</strong><span>个字段</span></div>
          <div><strong>{tableCount}</strong><span>张可用表</span></div>
        </div>
        <div className="dataset-switcher">
          {!multiMode ? (
            <label className="dataset-select">
              <span>数据集</span>
              <select
                value={primaryDatasetId}
                onChange={(event) => onSelectedDatasetsChange([event.target.value])}
                aria-label="切换数据集"
              >
                {datasetOptions.map((option) => (
                  <option key={option.id} value={option.id}>{option.name}</option>
                ))}
              </select>
            </label>
          ) : (
            <div className="dataset-multi-list" role="group" aria-label="选择参与联合查询的数据表">
              {datasetOptions.map((option) => {
                const checked = selectedDatasetIds.includes(option.id);
                return (
                  <label key={option.id} className={`dataset-multi-item ${checked ? "is-checked" : ""}`}>
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggleDatasetSelection(option.id)}
                    />
                    <span className="dataset-multi-item__name" title={option.name}>{option.name}</span>
                    {option.group_id && <code className="dataset-group-badge">{option.group_id.slice(-4)}</code>}
                  </label>
                );
              })}
            </div>
          )}
          <label className="upload-button" title="上传 CSV / 多 Sheet Excel / SQLite（≤50MB）">
            上传数据
            <input
              type="file"
              accept=".csv,.xlsx,.sqlite,.db"
              hidden
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) onUploadFile(file);
              }}
            />
          </label>
        </div>
      </section>

      <section className="sidebar-section sidebar-section--schema">
        <div className="section-heading">
          <div>
            <span className="section-label">Schema</span>
            <strong>
              <TableIcon />{" "}
              {workspaceTables.length > 1
                ? `${workspaceTables.length} 张选中表`
                : (workspaceTables[0]?.table_name ?? "orders")}
            </strong>
          </div>
          <button className="icon-button" type="button" onClick={onRefresh} aria-label="刷新数据概览">
            <RefreshIcon className={api.loading ? "is-spinning" : ""} />
          </button>
        </div>
        <label className="schema-search">
          <SearchIcon />
          <input ref={searchRef} value={columnQuery} onChange={(event) => setColumnQuery(event.target.value)} placeholder="搜索字段" aria-label="搜索字段" />
          <kbd>/</kbd>
        </label>
        <div className="column-list">
          {filteredTables.map((tbl) => (
            <details className="schema-table-group" key={tbl.dataset_id} open>
              {workspaceTables.length > 1 && (
                <summary className="schema-table-summary">
                  <span>{tbl.table_name}</span>
                  <code>{tbl.columns.length} 列</code>
                </summary>
              )}
              {tbl.columns.map((column) => (
                <div className="column-row" key={`${tbl.dataset_id}-${column.name}`}>
                  <span className={`column-glyph column-glyph--${column.type.toLowerCase()}`} />
                  <span className="column-name-wrap">
                    {column.name}
                    {shouldShowUniqueBadge(column) && <em className="col-badge">唯一</em>}
                    {column.is_all_null && <em className="col-badge is-warn">全空</em>}
                  </span>
                  <code>{column.type}</code>
                </div>
              ))}
            </details>
          ))}
          {totalMatchedCols === 0 && <p className="column-empty">没有匹配的字段</p>}
        </div>

        {selectedDatasetIds.length >= 2 && (
          <div className="relations-section">
            <div className="section-heading">
              <span className="section-label">表间关联 ({relations.length})</span>
              {onSaveRelations && workspaceTables.length >= 2 && (
                <button
                  type="button"
                  className="multi-toggle"
                  onClick={() => setShowRelForm((v) => !v)}
                >
                  {showRelForm ? "取消" : "+ 添加"}
                </button>
              )}
            </div>
            {relations.length === 0 ? (
              <p className="column-empty">暂未识别到关联边，可手动添加或由引擎推理</p>
            ) : (
              <div className="relations-list">
                {relations.map((rel) => {
                  const leftLabel = datasetNameMap.get(rel.left_dataset_id) ?? rel.left_dataset_id;
                  const rightLabel = datasetNameMap.get(rel.right_dataset_id) ?? rel.right_dataset_id;
                  return (
                    <div className="relation-pill" key={rel.id}>
                      <span title={`${leftLabel}.${rel.left_col} → ${rightLabel}.${rel.right_col}`}>
                        {leftLabel.split("::").pop()}.{rel.left_col} → {rightLabel.split("::").pop()}.{rel.right_col}
                      </span>
                      <code>{rel.cardinality}</code>
                      {onSaveRelations && (
                        <button
                          type="button"
                          onClick={() => void handleRemoveRelation(rel.id)}
                          aria-label="删除关联"
                          title="删除关联"
                        >
                          ×
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
            {showRelForm && (
              <div className="relation-form">
                <div className="relation-form__row">
                  <select value={relLeftDs} onChange={(e) => setRelLeftDs(e.target.value)} aria-label="左表">
                    {workspaceTables.map((t) => (
                      <option key={t.dataset_id} value={t.dataset_id}>{t.table_name}</option>
                    ))}
                  </select>
                  <select value={relLeftCol} onChange={(e) => setRelLeftCol(e.target.value)} aria-label="左列">
                    {leftCols.map((c) => (
                      <option key={c.name} value={c.name}>{c.name}</option>
                    ))}
                  </select>
                </div>
                <div className="relation-form__row">
                  <select value={relRightDs} onChange={(e) => setRelRightDs(e.target.value)} aria-label="右表">
                    {workspaceTables.map((t) => (
                      <option key={t.dataset_id} value={t.dataset_id}>{t.table_name}</option>
                    ))}
                  </select>
                  <select value={relRightCol} onChange={(e) => setRelRightCol(e.target.value)} aria-label="右列">
                    {rightCols.map((c) => (
                      <option key={c.name} value={c.name}>{c.name}</option>
                    ))}
                  </select>
                </div>
                <div className="relation-form__actions">
                  <select value={relCard} onChange={(e) => setRelCard(e.target.value as "N:1" | "1:N" | "1:1" | "M:N")} aria-label="基数">
                    <option value="N:1">N:1</option>
                    <option value="1:N">1:N</option>
                    <option value="1:1">1:1</option>
                    <option value="M:N">M:N</option>
                  </select>
                  <button
                    type="button"
                    className="upload-button"
                    disabled={relLeftDs === relRightDs}
                    onClick={() => void handleAddRelation()}
                  >
                    确认添加
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </section>

      <section className="history-section">
        <div className="section-heading"><span className="section-label">最近查询</span><span className="history-count">{history.length || "—"}</span></div>
        {history.length === 0 ? <p className="history-empty">运行一次查询后会出现在这里</p> : (
          <div className="history-list">
            {history.slice(0, 3).map((item) => (
              <button className="history-item" type="button" key={item.id} onClick={() => onHistorySelect(item)}>
                <span className={`history-item__dot ${item.status === "error" ? "is-error" : ""}`} />
                <span className="history-item__copy"><strong>{item.question}</strong><small>{item.rowCount == null ? "失败" : `${item.rowCount} 行 · ${item.executionTime == null ? "—" : `${item.executionTime.toFixed(2)}s`}`}</small></span>
              </button>
            ))}
          </div>
        )}
      </section>

      <footer className="sidebar-footer">
        {api.error ? (
          <StatusDot tone="warning" label={
            api.code === "AUTH_REQUIRED" ? "Key 无效，请重新粘贴"
              : api.code === "RATE_LIMITED" ? "请求受限，请稍后重试"
                : api.code === "NETWORK_ERROR" ? "网络错误，请检查连接"
                  : "API 未连接"
          } />
        ) : (
          <StatusDot tone={api.health?.database_ready ? "success" : "warning"} label={api.loading ? "正在连接数据服务" : "数据服务已连接"} />
        )}
        <span>SQLite · WAL</span>
      </footer>
      <section className="sidebar-section sidebar-section--key">
        <div className="section-label">访问密钥</div>
        <label className="key-field">
          <input
            ref={keyInputRef}
            type="password"
            value={apiKey}
            onChange={(event) => onApiKeyChange(event.target.value)}
            placeholder="dqc_…（管理员签发）"
            aria-label="API 访问密钥"
            autoComplete="off"
          />
          {apiKey && (
            <button type="button" onClick={() => onApiKeyChange("")} aria-label="清除密钥">清除</button>
          )}
        </label>
        {authRequired && (
          <p className="key-hint" role="alert">Key 无效或已吊销（401），请重新粘贴管理员签发的 Key。</p>
        )}
      </section>
    </aside>
  );
}
